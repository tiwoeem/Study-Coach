"""Unified async streaming LLM client supporting Cloud (Groq) and Local (Ollama / OpenAI-compatible) endpoints.

Keeps token streaming, <think>...</think> suppression, health probing, and barge-in
stream cancellation uniform across providers.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from groq import AsyncGroq

_OPEN_TAG = "<think>"
_CLOSE_TAG = "</think>"


class ThinkTagStripper:
    """Incremental streaming filter that strips <think>...</think> blocks across chunk boundaries."""

    def __init__(self) -> None:
        self._in_think = False
        self._pending = ""

    def push(self, chunk: str) -> str:
        if not chunk:
            return ""
        text = self._pending + chunk
        self._pending = ""
        out: List[str] = []

        while text:
            if self._in_think:
                end_idx = text.find(_CLOSE_TAG)
                if end_idx != -1:
                    text = text[end_idx + len(_CLOSE_TAG) :]
                    self._in_think = False
                    continue
                # Keep only a possible partial </think> prefix so discarded reasoning stays bounded
                keep = self._partial_suffix_len(text, _CLOSE_TAG)
                self._pending = text[len(text) - keep :] if keep else ""
                break

            start_idx = text.find(_OPEN_TAG)
            if start_idx != -1:
                if start_idx > 0:
                    out.append(text[:start_idx])
                text = text[start_idx + len(_OPEN_TAG) :]
                self._in_think = True
                continue

            keep = self._partial_suffix_len(text, _OPEN_TAG)
            if keep:
                if len(text) > keep:
                    out.append(text[:-keep])
                self._pending = text[len(text) - keep :]
            else:
                out.append(text)
            break

        return "".join(out)

    def flush(self) -> str:
        rem = "" if self._in_think else self._pending
        self._pending = ""
        self._in_think = False
        return rem

    @staticmethod
    def _partial_suffix_len(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0


def _normalize_provider(raw: str) -> str:
    val = (raw or "cloud").strip().lower()
    if val in ("local", "ollama", "openai-compatible"):
        return "local"
    if val in ("dummy", "mock"):
        return "dummy"
    return "cloud"


def _parse_bool(raw: str, default: bool = False) -> bool:
    val = (raw or "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _model_matches(target: str, candidate: str) -> bool:
    t = target.strip().lower()
    c = candidate.strip().lower()
    if not t or not c:
        return False
    if t == c:
        return True
    if ":" not in t and c == f"{t}:latest":
        return True
    return False


class LlmClient:
    """Provider-switched async LLM streamer with uniform chunk output."""

    def __init__(
        self,
        *,
        provider: Optional[str] = None,
        groq_api_key: Optional[str] = None,
        groq_model: Optional[str] = None,
        local_base_url: Optional[str] = None,
        local_model: Optional[str] = None,
        local_api_key: Optional[str] = None,
        local_think: Optional[bool] = None,
        local_keep_alive: Optional[str] = None,
        local_timeout_sec: Optional[float] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.provider = _normalize_provider(
            provider if provider is not None else os.getenv("LLM_PROVIDER", "cloud")
        )
        self.groq_api_key = (
            groq_api_key if groq_api_key is not None else os.getenv("GROQ_API_KEY", "")
        ).strip()
        self.groq_model = (
            groq_model if groq_model is not None else os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
        ).strip() or "openai/gpt-oss-20b"

        raw_base = (
            local_base_url
            if local_base_url is not None
            else os.getenv("LOCAL_LLM_BASE_URL", "http://localhost:11434")
        ).strip()
        self.local_base_url = (raw_base or "http://localhost:11434").rstrip("/")
        self.local_model = (
            local_model if local_model is not None else os.getenv("LOCAL_LLM_MODEL", "qwen3:4b")
        ).strip() or "qwen3:4b"
        self.local_api_key = (
            local_api_key if local_api_key is not None else os.getenv("LOCAL_LLM_API_KEY", "")
        ).strip()
        self.local_think = (
            local_think
            if local_think is not None
            else _parse_bool(os.getenv("LOCAL_LLM_THINK", "false"), default=False)
        )
        self.local_keep_alive = (
            local_keep_alive
            if local_keep_alive is not None
            else os.getenv("LOCAL_LLM_KEEP_ALIVE", "15m")
        ).strip() or "15m"

        try:
            raw_timeout = (
                local_timeout_sec
                if local_timeout_sec is not None
                else float(os.getenv("LOCAL_LLM_TIMEOUT_SEC", "120"))
            )
            self.local_timeout_sec = max(5.0, float(raw_timeout))
        except (TypeError, ValueError):
            self.local_timeout_sec = 120.0

        self._groq: Optional[AsyncGroq] = None
        self._http: Optional[httpx.AsyncClient] = None
        self._owns_http = False

        if self.provider == "local":
            parsed = urlparse(self.local_base_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    f"LOCAL_LLM_BASE_URL must be an http(s) URL, got: {self.local_base_url!r}"
                )
            self.local_wire_format, self.local_endpoint, self.local_health_url = (
                self._resolve_local_endpoints(self.local_base_url)
            )
            if http_client is not None:
                self._http = http_client
            else:
                self._http = httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        connect=5.0,
                        read=self.local_timeout_sec,
                        write=10.0,
                        pool=5.0,
                    )
                )
                self._owns_http = True
        else:
            self.local_wire_format = ""
            self.local_endpoint = ""
            self.local_health_url = ""
            if self.provider == "cloud" and self.groq_api_key and self.groq_api_key != "dummy":
                self._groq = AsyncGroq(api_key=self.groq_api_key)

    @staticmethod
    def _resolve_local_endpoints(base_url: str) -> tuple[str, str, str]:
        parsed = urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path.rstrip("/")

        if path.endswith("/chat/completions"):
            prefix = path[: -len("/chat/completions")]
            return "openai_sse", f"{origin}{path}", f"{origin}{prefix}/models"
        if path.endswith("/v1"):
            return "openai_sse", f"{origin}{path}/chat/completions", f"{origin}{path}/models"
        if path.endswith("/api/chat"):
            prefix = path[: -len("/api/chat")]
            return "ollama_ndjson", f"{origin}{path}", f"{origin}{prefix}/api/tags"
        return "ollama_ndjson", f"{origin}{path}/api/chat", f"{origin}{path}/api/tags"

    @property
    def active_model(self) -> str:
        return self.local_model if self.provider == "local" else self.groq_model

    @property
    def is_dummy(self) -> bool:
        return self.provider == "dummy" or (
            self.provider == "cloud" and self.groq_api_key == "dummy"
        )

    async def close(self) -> None:
        if self._groq is not None:
            close_fn = getattr(self._groq, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
            self._groq = None
        if self._http is not None and self._owns_http:
            await self._http.aclose()
        self._http = None

    def _local_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.local_api_key:
            headers["Authorization"] = f"Bearer {self.local_api_key}"
        return headers

    async def check_health(self) -> Dict[str, Any]:
        if self.is_dummy:
            return {
                "provider": self.provider,
                "mode": "dummy",
                "model": self.active_model,
                "configured": False,
                "model_available": False,
                "endpoint": "mock",
            }

        if self.provider == "cloud":
            has_key = bool(self.groq_api_key)
            return {
                "provider": "cloud",
                "mode": "live" if has_key else "missing",
                "model": self.groq_model,
                "configured": has_key,
                "model_available": has_key,
                "endpoint": "groq",
            }

        assert self._http is not None
        reachable = False
        model_available = False
        try:
            headers = (
                {"Authorization": f"Bearer {self.local_api_key}"}
                if self.local_api_key
                else {}
            )
            resp = await self._http.get(
                self.local_health_url,
                headers=headers,
                timeout=0.8,
            )
            if resp.status_code < 400:
                reachable = True
                data = resp.json()
                if self.local_wire_format == "ollama_ndjson":
                    models = data.get("models") or []
                    names = [str(m.get("name") or m.get("model") or "") for m in models]
                    model_available = any(_model_matches(self.local_model, n) for n in names)
                else:
                    items = data.get("data") or []
                    ids = [str(m.get("id") or "") for m in items]
                    model_available = (
                        any(_model_matches(self.local_model, mid) for mid in ids)
                        if ids
                        else True
                    )
        except Exception:
            reachable = False
            model_available = False

        return {
            "provider": "local",
            "mode": "local",
            "model": self.local_model,
            "configured": reachable,
            "model_available": model_available,
            "endpoint": self.local_endpoint,
        }

    async def stream_tokens(
        self, system_prompt: str, messages: List[Dict[str, str]]
    ) -> AsyncIterator[str]:
        if self.is_dummy:
            yield " Hello, this is a simulated local voice response for load and latency verification."
            await asyncio.sleep(0.02)
            return

        if self.provider == "cloud":
            if not self._groq:
                yield " Groq API key is not configured on the server. Please add it to your environment file."
                await asyncio.sleep(0.02)
                return

            stripper = ThinkTagStripper()
            stream = await self._groq.chat.completions.create(
                model=self.groq_model,
                messages=[{"role": "system", "content": system_prompt}, *messages],
                stream=True,
            )
            async for chunk in stream:
                token = chunk.choices[0].delta.content if chunk.choices else None
                if token:
                    clean = stripper.push(token)
                    if clean:
                        yield clean
            tail = stripper.flush()
            if tail:
                yield tail
            return

        if self.local_wire_format == "openai_sse":
            async for token in self._stream_openai_sse(system_prompt, messages):
                yield token
        else:
            async for token in self._stream_ollama_ndjson(system_prompt, messages):
                yield token

    async def _stream_ollama_ndjson(
        self, system_prompt: str, messages: List[Dict[str, str]]
    ) -> AsyncIterator[str]:
        assert self._http is not None
        base_payload: Dict[str, Any] = {
            "model": self.local_model,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
            "stream": True,
            "keep_alive": self.local_keep_alive,
        }
        headers = self._local_headers()
        include_think = True

        for attempt in range(2):
            payload = dict(base_payload)
            if include_think:
                payload["think"] = self.local_think

            stripper = ThinkTagStripper()
            async with self._http.stream(
                "POST", self.local_endpoint, json=payload, headers=headers
            ) as resp:
                if resp.status_code == 400 and include_think and attempt == 0:
                    # Older Ollama builds or non-thinking models may reject the "think" field
                    await resp.aread()
                    include_think = False
                    continue

                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="replace").strip()
                    raise RuntimeError(
                        f"Local Ollama error ({resp.status_code}): {err_body[:300] or resp.reason_phrase}"
                    )

                async for line in resp.aiter_lines():
                    raw = line.strip()
                    if not raw:
                        continue
                    data = json.loads(raw)
                    if data.get("error"):
                        raise RuntimeError(f"Local Ollama error: {data['error']}")
                    token = (data.get("message") or {}).get("content") or ""
                    if token:
                        clean = stripper.push(token)
                        if clean:
                            yield clean
                    if data.get("done"):
                        break

                tail = stripper.flush()
                if tail:
                    yield tail
                return

    async def _stream_openai_sse(
        self, system_prompt: str, messages: List[Dict[str, str]]
    ) -> AsyncIterator[str]:
        assert self._http is not None
        payload: Dict[str, Any] = {
            "model": self.local_model,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
            "stream": True,
        }
        headers = self._local_headers()
        stripper = ThinkTagStripper()

        async with self._http.stream(
            "POST", self.local_endpoint, json=payload, headers=headers
        ) as resp:
            if resp.status_code >= 400:
                err_body = (await resp.aread()).decode("utf-8", errors="replace").strip()
                raise RuntimeError(
                    f"Local LLM error ({resp.status_code}): {err_body[:300] or resp.reason_phrase}"
                )

            async for line in resp.aiter_lines():
                raw = line.strip()
                if not raw or not raw.startswith("data:"):
                    continue
                data_str = raw[5:].strip()
                if data_str == "[DONE]":
                    break
                data = json.loads(data_str)
                choices = data.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                token = delta.get("content") or ""
                if token:
                    clean = stripper.push(token)
                    if clean:
                        yield clean

            tail = stripper.flush()
            if tail:
                yield tail
