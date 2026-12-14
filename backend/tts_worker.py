"""Local Kokoro-82M Neural TTS ZeroMQ ROUTER worker (100% local ONNX inference).

Supports:
- Multi-process worker pool (--processes N) via spawn so each OS process owns an
  independent libespeak-ng state + Kokoro ONNX session without C lock contention.
- ZeroMQ deadlines + CANCEL zombie-work drops + PING/PONG heartbeat telemetry.
- Multiplexed DEALER v2, legacy DEALER v1, and legacy REQ wire formats over CurveZMQ+ZAP.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import fcntl
import json
import multiprocessing
import os
import re
import threading
import time
import urllib.request
from typing import Dict, Optional, Tuple

import numpy as np
import zmq
import zmq.asyncio
from kokoro_onnx import Kokoro

try:
    from backend import zmq_security
except ImportError:
    import zmq_security

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = (
    os.path.dirname(_THIS_DIR)
    if os.path.basename(_THIS_DIR) == "backend"
    else _THIS_DIR
)

DEFAULT_MODELS_DIR = os.getenv(
    "TTS_MODEL_DIR", os.path.join(_PROJECT_ROOT, "models", "kokoro")
)
MODEL_FILENAME = os.getenv("KOKORO_MODEL_FILENAME", "kokoro-v1.0.int8.onnx")
VOICES_FILENAME = os.getenv("KOKORO_VOICES_FILENAME", "voices-v1.0.bin")

RELEASE_TAGS = ("model-files-v1.0", "model-files-v1.1")
RELEASE_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download"

DEFAULT_VOICE = "af_heart"
OUTPUT_SAMPLE_RATE = 24000

VOICE_ALIASES: Dict[str, str] = {
    "en-US-JennyNeural": "af_heart",
    "en-US-AriaNeural": "af_bella",
    "en-US-SaraNeural": "af_sky",
    "en-US-GuyNeural": "am_michael",
    "en-US-DavisNeural": "am_fenrir",
    "en-US-TonyNeural": "am_adam",
    "en-GB-SoniaNeural": "bf_emma",
    "en-GB-RyanNeural": "bm_george",
    "en-IN-NeerjaNeural": "af_sarah",
    "en-IN-PrabhatNeural": "am_fenrir",
}

_HAS_SPEAKABLE_TEXT = re.compile(r"[A-Za-z0-9]")

# Global engine inside single-process or spawned child worker process
_PROCESS_ENGINE: Optional["LocalKokoroEngine"] = None
_cancelled_lock = threading.Lock()
_cancelled_reqs: Dict[bytes, float] = {}
_stats_lock = threading.Lock()
_stats = {
    "synthesized_clauses": 0,
    "zombie_drops": 0,
    "expired_drops": 0,
    "busy_rejects": 0,
}


def _inc_stat(key: str) -> None:
    with _stats_lock:
        _stats[key] += 1


def _mark_cancelled(req_id: bytes, ttl_sec: float = 60.0) -> None:
    now = time.monotonic()
    with _cancelled_lock:
        expired = [k for k, exp in _cancelled_reqs.items() if exp <= now]
        for k in expired:
            del _cancelled_reqs[k]
        _cancelled_reqs[req_id] = now + ttl_sec


def _is_cancelled(req_id: bytes | None) -> bool:
    if not req_id:
        return False
    now = time.monotonic()
    with _cancelled_lock:
        exp = _cancelled_reqs.get(req_id)
        return bool(exp and exp > now)


def _download_with_fallback(filename: str, dest_path: str) -> None:
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    part_path = f"{dest_path}.part"
    last_err: Exception | None = None

    for tag in RELEASE_TAGS:
        url = f"{RELEASE_BASE}/{tag}/{filename}"
        print(f"Downloading Kokoro asset: {url} ...")
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "voice-ai-study-coach/2.0"},
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                with open(part_path, "wb") as out_f:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        out_f.write(chunk)
            if os.path.getsize(part_path) < 1_000_000:
                raise RuntimeError(f"Downloaded file {filename} unexpectedly small")
            os.replace(part_path, dest_path)
            size_mb = os.path.getsize(dest_path) / (1024 * 1024)
            print(f"  ✓ Saved {filename} ({size_mb:.1f} MB)")
            return
        except Exception as exc:
            last_err = exc
            if os.path.exists(part_path):
                os.remove(part_path)
            print(f"  ! Attempt failed for tag '{tag}': {exc}")

    raise RuntimeError(f"Failed to download {filename}: {last_err}")


def ensure_kokoro_assets(models_dir: str = DEFAULT_MODELS_DIR) -> Tuple[str, str]:
    os.makedirs(models_dir, exist_ok=True)
    model_path = os.path.join(models_dir, MODEL_FILENAME)
    voices_path = os.path.join(models_dir, VOICES_FILENAME)

    if os.path.isfile(model_path) and os.path.isfile(voices_path):
        return model_path, voices_path

    lock_path = os.path.join(models_dir, ".download.lock")
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if not os.path.isfile(model_path):
                _download_with_fallback(MODEL_FILENAME, model_path)
            if not os.path.isfile(voices_path):
                _download_with_fallback(VOICES_FILENAME, voices_path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return model_path, voices_path


class LocalKokoroEngine:
    """Singleton local Kokoro-82M ONNX engine."""

    def __init__(self, models_dir: str = DEFAULT_MODELS_DIR) -> None:
        self.models_dir = models_dir
        self.model_path, self.voices_path = ensure_kokoro_assets(models_dir)
        self.kokoro = Kokoro(self.model_path, self.voices_path)
        self.available_voices = set(self.kokoro.get_voices())

    def resolve_voice_spec(self, voice_spec: str) -> Tuple[str, float, str]:
        raw_voice = (voice_spec or DEFAULT_VOICE).strip()
        speed = 1.0
        if "|" in raw_voice:
            raw_voice, raw_speed = raw_voice.split("|", 1)
            try:
                speed = float(raw_speed)
            except ValueError:
                speed = 1.0
        speed = max(0.65, min(1.6, speed))

        resolved = VOICE_ALIASES.get(raw_voice, raw_voice)
        if resolved not in self.available_voices:
            resolved = (
                DEFAULT_VOICE
                if DEFAULT_VOICE in self.available_voices
                else sorted(self.available_voices)[0]
            )

        lang = "en-gb" if resolved.startswith(("bf_", "bm_")) else "en-us"
        return resolved, speed, lang

    def synthesize_pcm(self, text: str, voice_spec: str) -> bytes:
        clean_text = " ".join((text or "").split())
        if not clean_text or not _HAS_SPEAKABLE_TEXT.search(clean_text):
            return b""

        voice_id, speed, lang = self.resolve_voice_spec(voice_spec)
        samples, sample_rate = self.kokoro.create(
            clean_text,
            voice=voice_id,
            speed=speed,
            lang=lang,
        )
        if sample_rate != OUTPUT_SAMPLE_RATE:
            raise RuntimeError(
                f"Expected Kokoro output at {OUTPUT_SAMPLE_RATE} Hz, got {sample_rate} Hz"
            )
        if samples is None or len(samples) == 0:
            return b""

        clipped = np.clip(samples, -1.0, 1.0)
        pcm_int16 = (clipped * 32767.0).astype("<i2")
        return pcm_int16.tobytes()


def _init_worker_process(models_dir: str) -> None:
    global _PROCESS_ENGINE
    _PROCESS_ENGINE = LocalKokoroEngine(models_dir)


def _synthesize_in_worker(
    text: str,
    voice_spec: str,
    deadline_ms: Optional[int],
    enqueued_at: float,
) -> Tuple[str, bytes, float, float]:
    """Top-level picklable worker entry point for ProcessPoolExecutor / ThreadPoolExecutor."""
    queue_ms = (time.perf_counter() - enqueued_at) * 1000.0
    if deadline_ms is not None and int(time.time() * 1000) > deadline_ms:
        return "EXPIRED", b"", queue_ms, 0.0

    assert _PROCESS_ENGINE is not None
    t_inf0 = time.perf_counter()
    pcm = _PROCESS_ENGINE.synthesize_pcm(text, voice_spec)
    infer_ms = (time.perf_counter() - t_inf0) * 1000.0
    return "OK", pcm, queue_ms, infer_ms


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local Kokoro-82M Neural TTS Worker")
    parser.add_argument("--port", type=int, default=int(os.getenv("TTS_PORT", "5556")))
    parser.add_argument("--workers", type=int, default=int(os.getenv("TTS_WORKERS", "4")))
    parser.add_argument(
        "--processes",
        type=int,
        default=int(os.getenv("TTS_PROCESSES", "1")),
        help="OS worker processes (>1 isolates libespeak-ng global C lock)",
    )
    parser.add_argument(
        "--max-queued",
        type=int,
        default=int(os.getenv("TTS_MAX_QUEUED", "24")),
    )
    parser.add_argument("--models-dir", type=str, default=DEFAULT_MODELS_DIR)
    parser.add_argument("--download-only", action="store_true")
    return parser.parse_args()


async def main_async(args: argparse.Namespace) -> None:
    global _PROCESS_ENGINE

    ensure_kokoro_assets(args.models_dir)

    num_processes = max(1, args.processes)
    if num_processes > 1:
        print(f"Starting Kokoro-82M ProcessPool ({num_processes} isolated spawn processes)...")
        executor: concurrent.futures.Executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=num_processes,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker_process,
            initargs=(args.models_dir,),
        )
        capacity = num_processes
    else:
        print("Initializing Local Kokoro-82M ONNX TTS Engine (single-process thread pool)...")
        _PROCESS_ENGINE = LocalKokoroEngine(args.models_dir)
        print(
            f"✓ Loaded '{MODEL_FILENAME}' with {len(_PROCESS_ENGINE.available_voices)} voices at {OUTPUT_SAMPLE_RATE} Hz."
        )
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, args.workers),
            thread_name_prefix="tts-worker",
        )
        capacity = max(1, args.workers)

    context = zmq.asyncio.Context()
    authenticator = zmq_security.start_zap_authenticator(context)
    socket = context.socket(zmq.ROUTER)
    socket.setsockopt(zmq.LINGER, 0)
    server_pub = zmq_security.configure_curve_server(socket)
    socket.bind(f"tcp://*:{args.port}")

    send_lock = asyncio.Lock()
    max_inflight = max(capacity, args.max_queued)
    inflight_count = 0
    loop = asyncio.get_running_loop()

    print(f"TTS Worker (ROUTER) listening on tcp://*:{args.port}")
    print(f"CurveZMQ + ZAP enabled (server key: {server_pub.decode()})")
    print(f"Mode: {'ProcessPool x' + str(num_processes) if num_processes > 1 else 'ThreadPool'} | Max Queued: {max_inflight}\n")

    background_tasks: set[asyncio.Task[None]] = set()

    async def send_reply(frames: list[bytes]) -> None:
        async with send_lock:
            await socket.send_multipart(frames)

    async def handle_rpc(
        client_id: bytes,
        empty: bytes,
        req_id: bytes | None,
        v2_envelope: bool,
        meta: dict,
        voice_spec: str,
        text: str,
    ) -> None:
        nonlocal inflight_count
        deadline_ms = meta.get("deadline_ms")
        trace_id = meta.get("trace_id", "")
        enqueued_at = time.perf_counter()

        try:
            if not text:
                status, pcm_bytes, q_ms, inf_ms = "OK", b"", 0.0, 0.0
            elif _is_cancelled(req_id):
                _inc_stat("zombie_drops")
                status, pcm_bytes, q_ms, inf_ms = "CANCELLED", b"", 0.0, 0.0
            elif deadline_ms is not None and int(time.time() * 1000) > deadline_ms:
                _inc_stat("expired_drops")
                status, pcm_bytes, q_ms, inf_ms = "EXPIRED", b"", 0.0, 0.0
            else:
                status, pcm_bytes, q_ms, inf_ms = await loop.run_in_executor(
                    executor,
                    _synthesize_in_worker,
                    text,
                    voice_spec,
                    deadline_ms,
                    enqueued_at,
                )
                if status == "EXPIRED":
                    _inc_stat("expired_drops")
                elif _is_cancelled(req_id):
                    _inc_stat("zombie_drops")
                    status, pcm_bytes = "CANCELLED", b""
                elif pcm_bytes:
                    _inc_stat("synthesized_clauses")
                    print(
                        f"[trace={trace_id or '-'}] [{voice_spec}] q={q_ms:.1f}ms inf={inf_ms:.1f}ms -> {len(pcm_bytes)}B"
                    )
        except Exception as exc:
            print(f"[trace={trace_id or '-'}] TTS Error: {exc}")
            status, pcm_bytes, q_ms, inf_ms = "ERROR", b"", 0.0, 0.0
        finally:
            inflight_count = max(0, inflight_count - 1)

        if v2_envelope and req_id is not None:
            metrics_bytes = json.dumps(
                {"queue_ms": round(q_ms, 2), "infer_ms": round(inf_ms, 2)}
            ).encode("utf-8")
            await send_reply(
                [client_id, empty, req_id, status.encode("utf-8"), pcm_bytes, metrics_bytes]
            )
        elif req_id is not None:
            await send_reply([client_id, empty, req_id, pcm_bytes])
        else:
            await send_reply([client_id, empty, pcm_bytes])

    try:
        while True:
            try:
                parts = await socket.recv_multipart()
                if len(parts) < 3:
                    continue

                client_id = parts[0]
                empty = parts[1]

                if parts[2] == b"__CTRL__" and len(parts) >= 5:
                    ctrl_req_id = parts[3]
                    cmd = parts[4]
                    if cmd == b"PING":
                        with _stats_lock:
                            snap = dict(_stats)
                        snap.update(
                            {
                                "inflight": inflight_count,
                                "queued": max(0, inflight_count - capacity),
                                "processes": num_processes,
                            }
                        )
                        await send_reply(
                            [client_id, empty, ctrl_req_id, b"OK", json.dumps(snap).encode("utf-8")]
                        )
                    elif cmd == b"CANCEL" and len(parts) >= 6:
                        _mark_cancelled(parts[5])
                    continue

                v2_envelope = False
                meta: dict = {}
                if len(parts) >= 6:
                    v2_envelope = True
                    req_id: bytes | None = parts[2]
                    try:
                        meta = json.loads(parts[3].decode("utf-8"))
                    except Exception:
                        meta = {}
                    voice_spec = parts[4].decode("utf-8", errors="replace")
                    text = parts[5].decode("utf-8", errors="replace")
                elif len(parts) == 5:
                    req_id = parts[2]
                    voice_spec = parts[3].decode("utf-8", errors="replace")
                    text = parts[4].decode("utf-8", errors="replace")
                elif len(parts) == 4:
                    req_id = None
                    voice_spec = parts[2].decode("utf-8", errors="replace")
                    text = parts[3].decode("utf-8", errors="replace")
                else:
                    req_id = None
                    voice_spec = DEFAULT_VOICE
                    text = parts[2].decode("utf-8", errors="replace")

                if v2_envelope and req_id is not None and inflight_count >= max_inflight:
                    _inc_stat("busy_rejects")
                    await send_reply([client_id, empty, req_id, b"BUSY", b"", b"{}"])
                    continue

                inflight_count += 1
                task = asyncio.create_task(
                    handle_rpc(
                        client_id,
                        empty,
                        req_id,
                        v2_envelope,
                        meta,
                        voice_spec,
                        text,
                    )
                )
                background_tasks.add(task)
                task.add_done_callback(background_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Router Error: {exc}")
    finally:
        for t in list(background_tasks):
            t.cancel()
        socket.close(linger=0)
        authenticator.stop()
        executor.shutdown(wait=False)
        context.term()


def main() -> None:
    args = parse_args()
    if args.download_only:
        model_path, voices_path = ensure_kokoro_assets(args.models_dir)
        print(f"Kokoro assets ready: {model_path}, {voices_path}")
        return

    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("Shutting down TTS worker...")


if __name__ == "__main__":
    main()
