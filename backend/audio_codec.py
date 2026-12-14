"""Pure-NumPy ITU-T G.711 mu-law (mu=255) codec for 2x wire audio compression."""

from __future__ import annotations

import math
import numpy as np

_MU = 255.0
_LOG_MU_PLUS_1 = math.log1p(_MU)


def _build_decode_lut() -> np.ndarray:
    u = np.arange(256, dtype=np.float64)
    y = (u / 127.5) - 1.0
    mag = (np.power(1.0 + _MU, np.abs(y)) - 1.0) / _MU
    pcm = np.sign(y) * mag * 32767.0
    return np.clip(np.round(pcm), -32768, 32767).astype("<i2")


_MULAW_TO_PCM16_LUT = _build_decode_lut()


def pcm16_to_mulaw(pcm_bytes: bytes) -> bytes:
    """Compress 16-bit little-endian signed PCM bytes into 8-bit G.711 mu-law bytes."""
    even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if even_len <= 0:
        return b""
    samples = np.frombuffer(pcm_bytes[:even_len], dtype="<i2").astype(np.float32) / 32768.0
    mag = np.log1p(_MU * np.abs(samples)) / _LOG_MU_PLUS_1
    encoded = np.sign(samples) * mag
    quantized = np.clip(np.round((encoded + 1.0) * 127.5), 0, 255).astype(np.uint8)
    return quantized.tobytes()


def mulaw_to_pcm16(ulaw_bytes: bytes) -> bytes:
    """Decompress 8-bit G.711 mu-law bytes back to 16-bit little-endian PCM bytes."""
    if not ulaw_bytes:
        return b""
    indices = np.frombuffer(ulaw_bytes, dtype=np.uint8)
    return _MULAW_TO_PCM16_LUT[indices].tobytes()
