"""Shared stateless ONNX Silero VAD engine with lightweight per-connection state.

Replaces torch.hub + per-connection copy.deepcopy(vad_model) (~2.1 MB/conn)
with a single process-wide onnxruntime InferenceSession and ~1.25 KB of
NumPy recurrent state + pre-roll ring buffer per WebSocket connection.
"""

from __future__ import annotations

import importlib.util
import os
from collections import deque
from typing import Optional, Tuple

import numpy as np
import onnxruntime as ort

SAMPLE_RATE = 16000
VAD_CHUNK_SIZE = 512
VAD_CONTEXT_SIZE = 64
BYTES_PER_VAD_FRAME = VAD_CHUNK_SIZE * 2  # 512 samples * int16 (2 bytes) = 1024 B

DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_PREROLL_FRAMES = 4       # 4 * 32ms = 128ms pre-roll prevents onset clipping
DEFAULT_SILENCE_FRAMES = 14      # ~448ms trailing silence triggers utterance end
DEFAULT_MAX_SPEECH_FRAMES = 300  # ~9.6s max single utterance
DEFAULT_MIN_SPEECH_FRAMES = 5    # ~160ms minimum speech burst


def resolve_silero_onnx_path() -> str:
    """Locate bundled silero_vad.onnx inside the installed silero_vad package without importing torch."""
    env_path = os.getenv("SILERO_VAD_ONNX_PATH", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path

    spec = importlib.util.find_spec("silero_vad")
    if spec and spec.origin:
        pkg_dir = os.path.dirname(spec.origin)
        candidate = os.path.join(pkg_dir, "data", "silero_vad.onnx")
        if os.path.isfile(candidate):
            return candidate

    raise FileNotFoundError(
        "Could not locate silero_vad/data/silero_vad.onnx. Ensure silero-vad is installed."
    )


class SileroOnnxEngine:
    """Thread-safe, stateless shared ONNX Runtime wrapper for Silero VAD."""

    def __init__(self, model_path: Optional[str] = None) -> None:
        self.model_path = model_path or resolve_silero_onnx_path()
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1

        available = ort.get_available_providers()
        providers = (
            ["CPUExecutionProvider"]
            if "CPUExecutionProvider" in available
            else available
        )
        self.session = ort.InferenceSession(
            self.model_path,
            providers=providers,
            sess_options=opts,
        )
        self._sr_array = np.array(SAMPLE_RATE, dtype=np.int64)

    def infer(
        self,
        chunk_with_context: np.ndarray,
        state: np.ndarray,
    ) -> Tuple[float, np.ndarray]:
        """Run one stateless forward pass given (1, 576) audio and (2, 1, 128) state."""
        out, next_state = self.session.run(
            None,
            {
                "input": chunk_with_context,
                "state": state,
                "sr": self._sr_array,
            },
        )
        return float(out[0, 0]), next_state


class SileroVadConnectionState:
    """Minimal per-WebSocket recurrent state (~1.25 KB) + pre-roll chunker."""

    def __init__(
        self,
        threshold: float = DEFAULT_VAD_THRESHOLD,
        preroll_frames: int = DEFAULT_PREROLL_FRAMES,
        silence_frames_limit: int = DEFAULT_SILENCE_FRAMES,
        max_speech_frames: int = DEFAULT_MAX_SPEECH_FRAMES,
        min_speech_frames: int = DEFAULT_MIN_SPEECH_FRAMES,
    ) -> None:
        self.threshold = threshold
        self.silence_frames_limit = silence_frames_limit
        self.max_speech_frames = max_speech_frames
        self.min_speech_frames = min_speech_frames

        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, VAD_CONTEXT_SIZE), dtype=np.float32)
        self.preroll: deque[bytes] = deque(maxlen=preroll_frames)
        self.pcm_buffer = bytearray()
        self.speech_buffer = bytearray()

        self.is_speaking = False
        self.silence_frames = 0
        self.speech_frames = 0

    @property
    def state_bytes(self) -> int:
        """Exact byte size of the recurrent tensors allocated for this connection."""
        return int(self.state.nbytes + self.context.nbytes)

    def reset_states(self) -> None:
        """Reset ONNX recurrent hidden state and context window."""
        self.state.fill(0.0)
        self.context.fill(0.0)

    def reset_utterance(self) -> None:
        """Clear utterance accumulators between turns while keeping stream alignment."""
        self.speech_buffer.clear()
        self.preroll.clear()
        self.is_speaking = False
        self.silence_frames = 0
        self.speech_frames = 0
        self.reset_states()

    def process_frame(
        self,
        frame_bytes: bytes,
        engine: SileroOnnxEngine,
    ) -> Tuple[float, Optional[bytes]]:
        """Process one 512-sample (1024-byte) frame. Returns (prob, completed_pcm_or_None)."""
        audio_int16 = np.frombuffer(frame_bytes, dtype=np.int16)
        audio_f32 = (audio_int16.astype(np.float32) / 32768.0).reshape(1, VAD_CHUNK_SIZE)
        model_input = np.concatenate((self.context, audio_f32), axis=1)

        speech_prob, next_state = engine.infer(model_input, self.state)
        self.state = next_state
        self.context = audio_f32[:, -VAD_CONTEXT_SIZE:]

        if speech_prob > self.threshold:
            if not self.is_speaking:
                self.is_speaking = True
                for pre_frame in self.preroll:
                    self.speech_buffer.extend(pre_frame)
                self.preroll.clear()
            self.silence_frames = 0
            self.speech_frames += 1
            self.speech_buffer.extend(frame_bytes)
        else:
            if self.is_speaking:
                self.silence_frames += 1
                self.speech_buffer.extend(frame_bytes)
            else:
                self.preroll.append(frame_bytes)

        reached_silence = self.is_speaking and self.silence_frames > self.silence_frames_limit
        reached_max_dur = self.is_speaking and self.speech_frames > self.max_speech_frames

        if self.is_speaking and (reached_max_dur or reached_silence):
            utterance = (
                bytes(self.speech_buffer)
                if self.speech_frames >= self.min_speech_frames
                else None
            )
            self.reset_utterance()
            return speech_prob, utterance

        return speech_prob, None
