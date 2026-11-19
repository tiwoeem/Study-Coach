import argparse
import asyncio
import os

# Avoid stale ~/.cache/huggingface/token causing 401 errors on public Whisper repos
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

import zmq
import zmq.asyncio
import numpy as np
from faster_whisper import WhisperModel

try:
    from backend import zmq_security
except ImportError:
    import zmq_security

# ──────────────────────────────────────────────────
# STT Model Selection
# ──────────────────────────────────────────────────
VALID_MODELS = {
    "tiny.en", "tiny",
    "base.en", "base",
    "small.en", "small",
    "medium.en", "medium",
    "large-v3",
    "distil-large-v3",
}

# In-memory model cache: { model_name: WhisperModel }
model_cache = {}


def parse_args():
    parser = argparse.ArgumentParser(description="STT Worker (faster-whisper) with M:N Batching")
    parser.add_argument("--workers", type=int, default=4,
                        help="Number of concurrent workers for CTranslate2 batching (default: 4)")
    parser.add_argument("--device", type=str, default="cpu",
                        choices=["cpu", "cuda"],
                        help="Device to run on (default: cpu)")
    parser.add_argument("--precision", type=str, default="int8",
                        choices=["int8", "float16", "float32"],
                        help="Compute type / precision (default: int8)")
    parser.add_argument("--port", type=int, default=5555,
                        help="ZeroMQ port to bind (default: 5555)")
    return parser.parse_args()


def get_model(model_name: str, device: str, precision: str, num_workers: int) -> WhisperModel:
    """Load model on first request, return cached instance on subsequent requests."""
    if model_name in model_cache:
        return model_cache[model_name]

    if model_name not in VALID_MODELS:
        print(f"WARNING: Unknown model '{model_name}', falling back to 'distil-large-v3'.")
        model_name = "distil-large-v3"

    print(f"Loading model '{model_name}' (device={device}, precision={precision}, workers={num_workers})...")
    try:
        model = WhisperModel(model_name, device=device, compute_type=precision, num_workers=num_workers, local_files_only=True)
    except Exception:
        try:
            model = WhisperModel(model_name, device=device, compute_type=precision, num_workers=num_workers)
        except Exception as download_err:
            print(f"WARNING: Could not load '{model_name}' ({download_err}); trying cached local fallback...")
            model = None
            for fallback in ("small.en", "tiny.en", "distil-large-v3"):
                if fallback == model_name:
                    continue
                try:
                    model = WhisperModel(fallback, device=device, compute_type=precision, num_workers=num_workers, local_files_only=True)
                    print(f"  ✓ Using local fallback model '{fallback}' for '{model_name}'.")
                    break
                except Exception:
                    continue
            if model is None:
                raise

    model_cache[model_name] = model
    print(f"  ✓ '{model_name}' loaded and cached. ({len(model_cache)} model(s) in cache)")
    return model


def process_audio(model_name: str, args, audio_bytes: bytes) -> str:
    """Blocking function to load model and process audio. Runs in a thread pool."""
    model = get_model(model_name, args.device, args.precision, args.workers)
    audio_data = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(audio_data, beam_size=5, vad_filter=True)
    text = "".join([segment.text for segment in segments]).strip()
    return text


async def handle_request(socket: zmq.asyncio.Socket, client_id: bytes, empty: bytes, requested_model: str, audio_bytes: bytes, args):
    """Handles a single request concurrently."""
    try:
        if not audio_bytes:
            await socket.send_multipart([client_id, empty, b""])
            return

        # Offload both model loading and transcription to thread pool so the async loop isn't blocked
        text = await asyncio.to_thread(process_audio, requested_model, args, audio_bytes)
        
        if text:
            print(f"[{requested_model}] Transcribed: {text}")

        # Send response back to the EXACT client via ROUTER socket
        await socket.send_multipart([client_id, empty, text.encode()])
        
    except Exception as e:
        print(f"STT Error: {e}")
        await socket.send_multipart([client_id, empty, b""])


async def main_async():
    args = parse_args()

    context = zmq.asyncio.Context()
    authenticator = zmq_security.start_zap_authenticator(context)
    socket = context.socket(zmq.ROUTER)
    server_pub = zmq_security.configure_curve_server(socket)
    socket.bind(f"tcp://*:{args.port}")

    print(f"STT Worker (ROUTER) listening on tcp://*:{args.port}")
    print(f"CurveZMQ + ZAP enabled (server key: {server_pub.decode()})")
    print(f"Concurrency: Up to {args.workers} concurrent requests will be batched.")
    print("Models will be loaded on-demand as clients request them.\n")

    background_tasks = set()

    try:
        while True:
            try:
                # Receive multi-part message from ROUTER:
                # [client_id, empty_frame, model_name, audio_bytes]
                # Wait, gateway is sending: [model_name, audio_bytes]
                # Since gateway uses REQ, it actually sends: [client_id, empty, model_name, audio_bytes]
                parts = await socket.recv_multipart()

                client_id = parts[0]
                empty = parts[1]

                # The remaining parts are what the Gateway explicitly sent
                if len(parts) >= 4:
                    requested_model = parts[2].decode()
                    audio_bytes = parts[3]
                else:
                    requested_model = "distil-large-v3"
                    audio_bytes = parts[2] if len(parts) > 2 else b""

                # Dispatch background task immediately
                task = asyncio.create_task(handle_request(socket, client_id, empty, requested_model, audio_bytes, args))
                background_tasks.add(task)
                task.add_done_callback(background_tasks.discard)

            except Exception as e:
                print(f"Router Error: {e}")
    finally:
        socket.close(linger=0)
        authenticator.stop()


def main():
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        print("Shutting down...")

if __name__ == "__main__":
    main()
