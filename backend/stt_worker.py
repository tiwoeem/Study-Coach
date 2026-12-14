"""Local Faster-Whisper STT ZeroMQ ROUTER worker with bounded LRU cache,
deadlines, explicit CANCEL zombie-work prevention, and PING/PONG stats.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Dict

# Avoid stale ~/.cache/huggingface/token causing 401 errors on public Whisper repos
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

import numpy as np
import zmq
import zmq.asyncio
from faster_whisper import WhisperModel

try:
    from backend import zmq_security
except ImportError:
    import zmq_security

VALID_MODELS = {
    "tiny.en",
    "tiny",
    "base.en",
    "base",
    "small.en",
    "small",
    "medium.en",
    "medium",
    "large-v3",
    "distil-large-v3",
}

DEFAULT_MODEL = "small.en"
PRELOAD_MODEL = os.getenv("STT_PRELOAD_MODEL", DEFAULT_MODEL).strip()

model_cache: OrderedDict[str, WhisperModel] = OrderedDict()
_cache_lock = threading.Lock()
_model_load_locks: Dict[str, threading.Lock] = {}

_cancelled_lock = threading.Lock()
_cancelled_reqs: Dict[bytes, float] = {}

_metrics_lock = threading.Lock()
_stats = {
    "cache_hits": 0,
    "cache_misses": 0,
    "cache_evictions": 0,
    "zombie_drops": 0,
    "expired_drops": 0,
    "busy_rejects": 0,
}


def _inc_stat(key: str) -> None:
    with _metrics_lock:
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="STT Worker (faster-whisper) with M:N Batching")
    parser.add_argument("--workers", type=int, default=4, help="Max CTranslate2 threads (default: 4)")
    parser.add_argument("--device", type=str, default="cpu", choices=["cpu", "cuda"])
    parser.add_argument("--precision", type=str, default="int8", choices=["int8", "float16", "float32"])
    parser.add_argument("--port", type=int, default=int(os.getenv("STT_PORT", "5555")))
    parser.add_argument(
        "--max-cached-models",
        type=int,
        default=int(os.getenv("STT_MAX_CACHED_MODELS", "2")),
    )
    parser.add_argument(
        "--max-queued",
        type=int,
        default=int(os.getenv("STT_MAX_QUEUED", "16")),
        help="Max concurrent/queued STT jobs before fast-failing BUSY",
    )
    parser.add_argument("--preload-model", type=str, default=PRELOAD_MODEL)
    return parser.parse_args()


def _get_load_lock(model_name: str) -> threading.Lock:
    with _cache_lock:
        if model_name not in _model_load_locks:
            _model_load_locks[model_name] = threading.Lock()
        return _model_load_locks[model_name]


def _load_whisper_instance(
    model_name: str,
    device: str,
    precision: str,
    num_workers: int,
    local_only_only: bool = False,
) -> WhisperModel:
    try:
        return WhisperModel(
            model_name,
            device=device,
            compute_type=precision,
            num_workers=num_workers,
            local_files_only=True,
        )
    except Exception:
        if local_only_only:
            raise
        try:
            return WhisperModel(
                model_name,
                device=device,
                compute_type=precision,
                num_workers=num_workers,
            )
        except Exception as download_err:
            print(
                f"WARNING: Could not load '{model_name}' ({download_err}); trying cached local fallback..."
            )
            for fallback in ("small.en", "tiny.en", "distil-large-v3"):
                if fallback == model_name:
                    continue
                try:
                    model = WhisperModel(
                        fallback,
                        device=device,
                        compute_type=precision,
                        num_workers=num_workers,
                        local_files_only=True,
                    )
                    print(f"  ✓ Using local fallback model '{fallback}' for '{model_name}'.")
                    return model
                except Exception:
                    continue
            raise


def get_model(
    model_name: str,
    device: str,
    precision: str,
    num_workers: int,
    max_cached_models: int = 2,
    local_only_only: bool = False,
) -> WhisperModel:
    if model_name not in VALID_MODELS:
        model_name = DEFAULT_MODEL

    with _cache_lock:
        if model_name in model_cache:
            model_cache.move_to_end(model_name)
            _inc_stat("cache_hits")
            return model_cache[model_name]

    load_lock = _get_load_lock(model_name)
    with load_lock:
        with _cache_lock:
            if model_name in model_cache:
                model_cache.move_to_end(model_name)
                _inc_stat("cache_hits")
                return model_cache[model_name]

        _inc_stat("cache_misses")
        print(
            f"Loading STT model '{model_name}' (device={device}, precision={precision}, workers={num_workers})..."
        )
        model = _load_whisper_instance(
            model_name,
            device,
            precision,
            num_workers,
            local_only_only=local_only_only,
        )

        with _cache_lock:
            while len(model_cache) >= max(1, max_cached_models):
                evicted, _ = model_cache.popitem(last=False)
                _inc_stat("cache_evictions")
                print(f"  ↺ Evicted LRU STT model '{evicted}' from cache (limit={max_cached_models}).")
            model_cache[model_name] = model
            print(f"  ✓ '{model_name}' cached. ({len(model_cache)}/{max_cached_models} in cache)")
        return model


def prewarm_model(args: argparse.Namespace) -> None:
    if not args.preload_model:
        return
    try:
        get_model(
            args.preload_model,
            args.device,
            args.precision,
            args.workers,
            max_cached_models=args.max_cached_models,
            local_only_only=True,
        )
    except Exception:
        print(f"Pre-warm skipped: '{args.preload_model}' not yet in local HF cache.")


def process_audio(
    model_name: str,
    args: argparse.Namespace,
    audio_bytes: bytes,
    req_id: bytes | None,
    deadline_ms: int | None,
    enqueued_at: float,
) -> tuple[str, str, float, float]:
    """Run inside worker thread pool: checks cancellation/deadline before transcription."""
    queue_ms = (time.perf_counter() - enqueued_at) * 1000.0
    if _is_cancelled(req_id):
        _inc_stat("zombie_drops")
        return "CANCELLED", "", queue_ms, 0.0
    if deadline_ms is not None and int(time.time() * 1000) > deadline_ms:
        _inc_stat("expired_drops")
        return "EXPIRED", "", queue_ms, 0.0

    t_inf0 = time.perf_counter()
    model = get_model(
        model_name,
        args.device,
        args.precision,
        args.workers,
        max_cached_models=args.max_cached_models,
    )
    audio_data = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(audio_data, beam_size=5, vad_filter=True)
    text = "".join(segment.text for segment in segments).strip()
    infer_ms = (time.perf_counter() - t_inf0) * 1000.0
    return "OK", text, queue_ms, infer_ms


async def main_async() -> None:
    args = parse_args()

    context = zmq.asyncio.Context()
    authenticator = zmq_security.start_zap_authenticator(context)
    socket = context.socket(zmq.ROUTER)
    socket.setsockopt(zmq.LINGER, 0)
    server_pub = zmq_security.configure_curve_server(socket)
    socket.bind(f"tcp://*:{args.port}")

    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, args.workers),
        thread_name_prefix="stt-worker",
    )
    send_lock = asyncio.Lock()
    max_inflight = max(args.workers, args.max_queued)
    inflight_count = 0

    loop = asyncio.get_running_loop()
    loop.run_in_executor(executor, prewarm_model, args)

    print(f"STT Worker (ROUTER) listening on tcp://*:{args.port}")
    print(f"CurveZMQ + ZAP enabled (server key: {server_pub.decode()})")
    print(f"Concurrency: {args.workers} threads | Max Queued: {max_inflight} | LRU: {args.max_cached_models}")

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
        requested_model: str,
        audio_bytes: bytes,
    ) -> None:
        nonlocal inflight_count
        deadline_ms = meta.get("deadline_ms")
        trace_id = meta.get("trace_id", "")
        enqueued_at = time.perf_counter()

        try:
            if not audio_bytes:
                status, text, q_ms, inf_ms = "OK", "", 0.0, 0.0
            else:
                status, text, q_ms, inf_ms = await loop.run_in_executor(
                    executor,
                    process_audio,
                    requested_model,
                    args,
                    audio_bytes,
                    req_id,
                    deadline_ms,
                    enqueued_at,
                )
                if status == "OK" and text:
                    print(
                        f"[trace={trace_id or '-'}] [{requested_model}] q={q_ms:.1f}ms inf={inf_ms:.1f}ms | {text}"
                    )
        except Exception as exc:
            print(f"[trace={trace_id or '-'}] STT Error: {exc}")
            status, text, q_ms, inf_ms = "ERROR", "", 0.0, 0.0
        finally:
            inflight_count = max(0, inflight_count - 1)

        if v2_envelope and req_id is not None:
            metrics_bytes = json.dumps(
                {"queue_ms": round(q_ms, 2), "infer_ms": round(inf_ms, 2)}
            ).encode("utf-8")
            await send_reply(
                [client_id, empty, req_id, status.encode("utf-8"), text.encode("utf-8"), metrics_bytes]
            )
        elif req_id is not None:
            await send_reply([client_id, empty, req_id, text.encode("utf-8")])
        else:
            await send_reply([client_id, empty, text.encode("utf-8")])

    try:
        while True:
            try:
                parts = await socket.recv_multipart()
                if len(parts) < 3:
                    continue

                client_id = parts[0]
                empty = parts[1]

                # Control messages: [client_id, empty, b"__CTRL__", req_id, cmd, ...]
                if parts[2] == b"__CTRL__" and len(parts) >= 5:
                    ctrl_req_id = parts[3]
                    cmd = parts[4]
                    if cmd == b"PING":
                        with _cache_lock:
                            cached = list(model_cache.keys())
                        with _metrics_lock:
                            snap = dict(_stats)
                        snap.update(
                            {
                                "inflight": inflight_count,
                                "queued": max(0, inflight_count - args.workers),
                                "cached_models": cached,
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
                    requested_model = parts[4].decode("utf-8", errors="replace")
                    audio_bytes = parts[5]
                elif len(parts) == 5:
                    req_id = parts[2]
                    requested_model = parts[3].decode("utf-8", errors="replace")
                    audio_bytes = parts[4]
                elif len(parts) == 4:
                    req_id = None
                    requested_model = parts[2].decode("utf-8", errors="replace")
                    audio_bytes = parts[3]
                else:
                    req_id = None
                    requested_model = DEFAULT_MODEL
                    audio_bytes = parts[2]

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
                        requested_model,
                        audio_bytes,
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
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        print("Shutting down STT worker...")


if __name__ == "__main__":
    main()
