"""Abbreviation-safe, prosody-aware clause chunker for streaming LLM -> TTS."""

from __future__ import annotations

import re
from typing import List

ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "etc",
        "eg",
        "ie",
        "fig",
        "no",
        "inc",
        "ltd",
        "vol",
        "al",
        "dept",
        "est",
    }
)

_SENTENCE_BOUNDARY_RE = re.compile(r"([.!?]+)(\s+)")
_PROSODIC_BREAK_RE = re.compile(r"([,;:]\s+|—\s+)")
_INITIALS_RE = re.compile(r"^(?:[A-Za-z]\.)+[A-Za-z]?$")


def _preceding_token(text: str, punct_idx: int) -> str:
    prefix = text[:punct_idx]
    parts = prefix.rsplit(None, 1)
    return parts[-1] if parts else ""


def _is_false_period(text: str, match: re.Match[str]) -> bool:
    punct = match.group(1)
    if "." not in punct or len(punct) > 1:
        return False

    punct_idx = match.start(1)
    token = _preceding_token(text, punct_idx)
    if not token:
        return True

    stripped = token.strip("\"'([{")
    # Dotted initials like "e.g." or "U.S."
    if _INITIALS_RE.match(stripped + "."):
        return True

    normalized = stripped.rstrip(".").replace(".", "").lower()
    if normalized in ABBREVIATIONS:
        return True

    # Single-letter initials like "J."
    if len(stripped) == 1 and stripped.isalpha():
        return True

    return False


class ClauseChunker:
    """Incrementally splits streamed LLM tokens into natural TTS-ready clauses."""

    def __init__(self, min_words: int = 2, long_clause_words: int = 14) -> None:
        self._buf = ""
        self.min_words = min_words
        self.long_clause_words = long_clause_words

    def push(self, token: str) -> List[str]:
        if not token:
            return []
        self._buf += token
        emitted: List[str] = []

        while True:
            split_done = False
            search_pos = 0
            while True:
                m = _SENTENCE_BOUNDARY_RE.search(self._buf, search_pos)
                if not m:
                    break
                if _is_false_period(self._buf, m):
                    search_pos = m.end()
                    continue

                candidate = self._buf[: m.start(2)].strip()
                word_count = len(candidate.split())
                if word_count >= self.min_words or m.group(1) != ".":
                    if candidate:
                        emitted.append(candidate)
                    self._buf = self._buf[m.end(2) :]
                    split_done = True
                break

            if split_done:
                continue

            # Split overly long sentences at secondary punctuation to keep TTFA low
            words = self._buf.split()
            if len(words) >= self.long_clause_words:
                for pm in _PROSODIC_BREAK_RE.finditer(self._buf):
                    prefix = self._buf[: pm.end(1)].strip()
                    if len(prefix.split()) >= 7:
                        emitted.append(prefix)
                        self._buf = self._buf[pm.end(1) :].lstrip()
                        split_done = True
                        break
                if split_done:
                    continue

            break

        return emitted

    def flush(self) -> List[str]:
        rem = self._buf.strip()
        self._buf = ""
        return [rem] if rem else []
