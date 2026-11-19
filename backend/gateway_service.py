import asyncio
import copy
import json
import mimetypes
import os
import re
import time
from urllib.parse import urlparse
import numpy as np
import torch
import zmq
import zmq.asyncio
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, FileResponse
from groq import AsyncGroq
from prometheus_client import make_asgi_app, Histogram

try:
    from backend import zmq_security
except ImportError:
    import zmq_security

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)


def _load_dotenv() -> None:
    """Load key=value pairs from .env in project root or backend dir if present."""
    env_path = next(
        (p for p in (os.path.join(PROJECT_ROOT, ".env"), os.path.join(BASE_DIR, ".env")) if os.path.exists(p)),
        None,
    )
    if not env_path:
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)


_load_dotenv()

# Configuration
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
STT_WORKER_ADDR = os.getenv("STT_WORKER_ADDR", "tcp://localhost:5555")
TTS_WORKER_ADDR = os.getenv("TTS_WORKER_ADDR", "tcp://localhost:5556")
SAMPLE_RATE = 16000
VAD_CHUNK_SIZE = 512
MAX_SPEECH_DURATION_SEC = 5.0
VAD_THRESHOLD = 0.5
SILENCE_DURATION_SEC = 0.5
MIN_SPEECH_FRAMES = 5
TURN_DONE_SIGNAL = "__TURN_DONE__"
ZMQ_TIMEOUT_MS = 30000

SYSTEM_PROMPT = """You are an elite, highly engaging Voice AI Study Coach. You are conversing with a student via a low-latency speech-to-speech interface.

CRITICAL INSTRUCTIONS FOR SPOKEN AUDIO:
- Keep it Brief: Limit your responses to 1-3 short sentences. The user is talking to you, not reading a textbook.
- No Formatting: Do NOT use markdown, asterisks, bullet points, code blocks, or special characters. The text you generate is being sent directly to a Text-to-Speech engine.
- Spell Out Numbers/Symbols: Write "one hundred percent" instead of "100%", and "equals" instead of "=".
- Conversational Tone: Use filler words naturally (e.g., "Got it," "Right," "Let's see"). Ask quick follow-up questions to test their understanding.
- Socratic Method: Do not just give the answer. Guide the student to the answer by asking targeted, thought-provoking questions."""

vad_model = None
vad_utils = None
groq_client = None
zmq_context = None

# Prometheus Metrics
vad_processing_metric = Histogram('voiceai_vad_processing_seconds', 'Time spent running VAD on an audio chunk')
stt_processing_metric = Histogram('voiceai_stt_processing_seconds', 'STT Worker Round Trip Time')
llm_ttft_metric = Histogram('voiceai_llm_ttft_seconds', 'LLM Time To First Token')
tts_processing_metric = Histogram('voiceai_tts_processing_seconds', 'TTS Worker Round Trip Time')

app = FastAPI()

# Mount Prometheus endpoint
metrics_app = make_asgi_app()
app.mount("/metrics", metrics_app)


def get_frontend_dir() -> str | None:
    """Return whichever built frontend directory exists and is newest."""
    candidates = [
        os.path.join(PROJECT_ROOT, "frontend", "dist"),
        os.path.join(BASE_DIR, "frontend_dist"),
        os.path.join(PROJECT_ROOT, "frontend_dist"),
    ]
    existing = [d for d in candidates if os.path.exists(os.path.join(d, "index.html"))]
    if not existing:
        return None
    return max(existing, key=lambda d: os.path.getmtime(os.path.join(d, "index.html")))


def _safe_asset_response(base_dir: str, rel_path: str) -> FileResponse:
    """Serve a file inside base_dir safely with explicit MIME type."""
    root = os.path.abspath(base_dir)
    target = os.path.abspath(os.path.join(root, rel_path))
    if os.path.commonpath([root, target]) != root or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="Asset not found")
    media_type, _ = mimetypes.guess_type(target)
    if target.endswith(".js"):
        media_type = "application/javascript"
    elif target.endswith(".css"):
        media_type = "text/css"
    elif target.endswith(".svg"):
        media_type = "image/svg+xml"
    return FileResponse(target, media_type=media_type)


@app.get("/", response_class=HTMLResponse)
async def get_index():
    frontend_dir = get_frontend_dir()
    if frontend_dir:
        return FileResponse(os.path.join(frontend_dir, "index.html"), media_type="text/html")
    return HTMLResponse("<h1>Frontend not built. Run: cd frontend && npm run build</h1>", status_code=503)


@app.get("/assets/{file_path:path}")
async def get_asset(file_path: str):
    frontend_dir = get_frontend_dir()
    if not frontend_dir:
        raise HTTPException(status_code=404, detail="Frontend assets not built")
    return _safe_asset_response(os.path.join(frontend_dir, "assets"), file_path)


@app.get("/favicon.svg")
async def get_favicon():
    for d in [get_frontend_dir(), os.path.join(BASE_DIR, "frontend_dist"), os.path.join(PROJECT_ROOT, "frontend_dist")]:
        if d and os.path.isfile(os.path.join(d, "favicon.svg")):
            return _safe_asset_response(d, "favicon.svg")
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/icons.svg")
async def get_icons():
    for d in [get_frontend_dir(), os.path.join(BASE_DIR, "frontend_dist"), os.path.join(PROJECT_ROOT, "frontend_dist")]:
        if d and os.path.isfile(os.path.join(d, "icons.svg")):
            return _safe_asset_response(d, "icons.svg")
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard():
    dashboard_path = next(
        (p for p in (os.path.join(BASE_DIR, "dashboard.html"), os.path.join(PROJECT_ROOT, "dashboard.html")) if os.path.exists(p)),
        os.path.join(BASE_DIR, "dashboard.html"),
    )
    with open(dashboard_path, "r", encoding="utf-8") as f:
        return f.read()


async def _check_tcp(addr: str, timeout: float = 0.5) -> bool:
    """Non-blocking TCP reachability probe for ZeroMQ workers."""
    parsed = urlparse(addr)
    host = parsed.hostname or "localhost"
    port = parsed.port
    if not port:
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


@app.get("/api/health")
async def get_health():
    stt_ok, tts_ok = await asyncio.gather(
        _check_tcp(STT_WORKER_ADDR),
        _check_tcp(TTS_WORKER_ADDR),
    )
    if GROQ_API_KEY == "dummy":
        groq_mode = "dummy"
    elif GROQ_API_KEY:
        groq_mode = "live"
    else:
        groq_mode = "missing"
    return {
        "gateway": "ok",
        "vad_loaded": vad_model is not None,
        "groq_configured": groq_mode == "live",
        "groq_mode": groq_mode,
        "groq_model": GROQ_MODEL,
        "stt_worker": stt_ok,
        "tts_worker": tts_ok,
        "zmq_security": "CURVE+ZAP",
        "frontend_built": get_frontend_dir() is not None,
    }


@app.on_event("startup")
async def startup_event():
    global vad_model, vad_utils, groq_client, zmq_context

    if not GROQ_API_KEY:
        print("WARNING: GROQ_API_KEY is not set. Add it to .env or export it before starting live LLM sessions.")

    print("Loading VAD model (Silero)...")
    vad_model, vad_utils = torch.hub.load(
        repo_or_dir='snakers4/silero-vad',
        model='silero_vad',
        force_reload=False,
        trust_repo=True,
    )

    if GROQ_API_KEY and GROQ_API_KEY != "dummy":
        print("Initializing Groq client...")
        groq_client = AsyncGroq(api_key=GROQ_API_KEY)
    else:
        groq_client = None
        print("Groq client running in fallback/dummy mode.")

    print("Initializing ZeroMQ Async Context with CurveZMQ...")
    zmq_security.load_client_keys()
    zmq_context = zmq.asyncio.Context()
    print("Gateway ready to receive WebSockets.")


def _create_req_socket(addr: str) -> zmq.asyncio.Socket:
    sock = zmq_context.socket(zmq.REQ)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt(zmq.RCVTIMEO, ZMQ_TIMEOUT_MS)
    zmq_security.configure_curve_client(sock)
    sock.connect(addr)
    return sock


async def vad_processor_task(audio_in_queue: asyncio.Queue, stt_req_queue: asyncio.Queue, ws_out_queue: asyncio.Queue):
    """Reads incoming audio, runs VAD, and chunks utterances for STT."""
    local_vad_model = copy.deepcopy(vad_model)
    local_vad_model.reset_states()

    buffer = bytearray()
    speech_buffer = bytearray()
    is_speaking = False
    silence_frames = 0
    speech_frames = 0

    bytes_per_chunk = VAD_CHUNK_SIZE * 2

    try:
        while True:
            audio_chunk = await audio_in_queue.get()
            if audio_chunk is None:
                await stt_req_queue.put(None)
                break

            buffer.extend(audio_chunk)

            while len(buffer) >= bytes_per_chunk:
                frame = buffer[:bytes_per_chunk]
                del buffer[:bytes_per_chunk]

                t0 = time.perf_counter()
                audio_int16 = np.frombuffer(frame, dtype=np.int16)
                audio_float32 = audio_int16.astype(np.float32) / 32768.0

                tensor = torch.from_numpy(audio_float32)
                speech_prob = await asyncio.to_thread(lambda: local_vad_model(tensor, SAMPLE_RATE).item())
                vad_processing_metric.observe(time.perf_counter() - t0)

                if speech_prob > VAD_THRESHOLD:
                    if not is_speaking:
                        is_speaking = True
                    silence_frames = 0
                    speech_frames += 1
                    speech_buffer.extend(frame)
                else:
                    if is_speaking:
                        silence_frames += 1
                        speech_buffer.extend(frame)

                reached_silence = is_speaking and silence_frames > 20
                reached_max_duration = is_speaking and speech_frames > 300

                if is_speaking and (reached_max_duration or reached_silence):
                    if speech_frames >= MIN_SPEECH_FRAMES:
                        print(f"VAD chunking: Max Duration: {reached_max_duration}, Silence: {reached_silence}, Frames: {speech_frames}")
                        await ws_out_queue.put(("text", json.dumps({"type": "vad_triggered"})))
                        await stt_req_queue.put(bytes(speech_buffer))
                    else:
                        print(f"VAD discarded short burst ({speech_frames} frames)")

                    speech_buffer = bytearray()
                    is_speaking = False
                    silence_frames = 0
                    speech_frames = 0
                    local_vad_model.reset_states()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"VAD Error: {e}")
        raise


async def stt_client_task(stt_req_queue: asyncio.Queue, llm_queue: asyncio.Queue, ws_out_queue: asyncio.Queue, stt_model: str):
    """Sends audio over ZMQ to STT worker and receives transcribed text."""
    stt_socket = _create_req_socket(STT_WORKER_ADDR)

    try:
        while True:
            audio_bytes = await stt_req_queue.get()
            if audio_bytes is None:
                await llm_queue.put(None)
                break

            try:
                t0 = time.perf_counter()
                await stt_socket.send_multipart([stt_model.encode(), audio_bytes])
                text = await stt_socket.recv_string()
                stt_processing_metric.observe(time.perf_counter() - t0)
            except Exception as e:
                print(f"STT Worker Request Error: {e}")
                stt_socket.close()
                stt_socket = _create_req_socket(STT_WORKER_ADDR)
                await ws_out_queue.put(("text", json.dumps({"type": "error", "message": "Speech recognition worker unreachable or timed out."})))
                await ws_out_queue.put(("text", json.dumps({"type": "ai_done"})))
                await ws_out_queue.put(("text", json.dumps({"type": "tts_done"})))
                continue

            if text:
                print(f"STT Gateway received: {text}")
                await ws_out_queue.put(("text", json.dumps({"type": "user", "text": text})))
                await llm_queue.put(text)
            else:
                await ws_out_queue.put(("text", json.dumps({"type": "ai_done"})))
                await ws_out_queue.put(("text", json.dumps({"type": "tts_done"})))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"STT Client Task Error: {e}")
        raise
    finally:
        stt_socket.close()


async def llm_processor_task(llm_queue: asyncio.Queue, tts_req_queue: asyncio.Queue, ws_out_queue: asyncio.Queue):
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    try:
        while True:
            user_text = await llm_queue.get()
            if user_text is None:
                await tts_req_queue.put(None)
                break

            messages.append({"role": "user", "content": user_text})

            try:
                if GROQ_API_KEY == "dummy" or not groq_client:
                    simulated_text = (
                        " Hello, this is a simulated LLM response for load testing."
                        if GROQ_API_KEY == "dummy"
                        else " Groq API key is not configured on the server. Please add it to your environment file."
                    )

                    async def fallback_stream(reply_text: str):
                        class Delta:
                            content = reply_text
                        class Choice:
                            delta = Delta()
                        class Chunk:
                            choices = [Choice()]
                        yield Chunk()
                        await asyncio.sleep(0.05)

                    stream = fallback_stream(simulated_text)
                else:
                    stream = await groq_client.chat.completions.create(
                        model=GROQ_MODEL,
                        messages=messages,
                        stream=True,
                    )

                current_clause = ""
                full_response = ""

                t0 = time.perf_counter()
                first_token_received = False

                async for chunk in stream:
                    token = chunk.choices[0].delta.content
                    if token:
                        if not first_token_received:
                            llm_ttft_metric.observe(time.perf_counter() - t0)
                            first_token_received = True

                        full_response += token
                        current_clause += token

                        await ws_out_queue.put(("text", json.dumps({"type": "ai_delta", "text": token})))

                        match = re.search(r'([.!?]+)', current_clause)
                        if match:
                            split_idx = match.end()
                            clause_to_send = current_clause[:split_idx].strip()
                            remainder = current_clause[split_idx:].lstrip()

                            if clause_to_send:
                                print(f"LLM Clause: {clause_to_send}")
                                await tts_req_queue.put(clause_to_send)

                            current_clause = remainder

                if current_clause.strip():
                    print(f"LLM Clause (Final): {current_clause.strip()}")
                    await tts_req_queue.put(current_clause.strip())

                messages.append({"role": "assistant", "content": full_response})
                await ws_out_queue.put(("text", json.dumps({"type": "ai_done"})))
                await tts_req_queue.put(TURN_DONE_SIGNAL)
            except Exception as e:
                print(f"LLM Turn Error: {e}")
                if messages and messages[-1].get("role") == "user":
                    messages.pop()
                await ws_out_queue.put(("text", json.dumps({"type": "error", "message": f"LLM error: {e}"})))
                await ws_out_queue.put(("text", json.dumps({"type": "ai_done"})))
                await tts_req_queue.put(TURN_DONE_SIGNAL)

    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"LLM Processor Error: {e}")
        raise


async def tts_client_task(tts_req_queue: asyncio.Queue, ws_out_queue: asyncio.Queue, tts_voice: str):
    """Sends text over ZMQ to TTS worker and receives synthesized audio bytes."""
    tts_socket = _create_req_socket(TTS_WORKER_ADDR)

    try:
        while True:
            text = await tts_req_queue.get()
            if text is None:
                break
            if text == TURN_DONE_SIGNAL:
                await ws_out_queue.put(("text", json.dumps({"type": "tts_done"})))
                continue

            try:
                print(f"TTS Gateway sending: [{tts_voice}] {text}")
                t0 = time.perf_counter()
                await tts_socket.send_multipart([tts_voice.encode(), text.encode()])
                audio_bytes = await tts_socket.recv()
                tts_processing_metric.observe(time.perf_counter() - t0)

                if audio_bytes:
                    chunk_size = 4096
                    for i in range(0, len(audio_bytes), chunk_size):
                        await ws_out_queue.put(("binary", audio_bytes[i:i+chunk_size]))
            except Exception as e:
                print(f"TTS Worker Request Error: {e}")
                tts_socket.close()
                tts_socket = _create_req_socket(TTS_WORKER_ADDR)
                await ws_out_queue.put(("text", json.dumps({"type": "error", "message": "Text-to-speech worker unreachable or timed out."})))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"TTS Client Task Error: {e}")
        raise
    finally:
        tts_socket.close()


@app.websocket("/ws/audio")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("Client connected via WebSocket.")

    try:
        config_raw = await websocket.receive_text()
        config = json.loads(config_raw)
    except WebSocketDisconnect:
        print("Client disconnected before sending config.")
        return
    except Exception:
        print("Malformed config received, closing connection.")
        try:
            await websocket.close(code=1003, reason="Invalid JSON config")
        except Exception:
            pass
        return

    tts_voice = config.get("tts_voice", "en-US-JennyNeural")
    stt_model = config.get("stt_model", "distil-large-v3")
    print(f"Client config — Voice: {tts_voice} | STT: {stt_model}")

    audio_in_queue = asyncio.Queue()
    stt_req_queue = asyncio.Queue()
    llm_queue = asyncio.Queue()
    tts_req_queue = asyncio.Queue()
    ws_out_queue = asyncio.Queue()  # Unified: ("binary", bytes) or ("text", str)

    tasks = [
        asyncio.create_task(vad_processor_task(audio_in_queue, stt_req_queue, ws_out_queue)),
        asyncio.create_task(stt_client_task(stt_req_queue, llm_queue, ws_out_queue, stt_model)),
        asyncio.create_task(llm_processor_task(llm_queue, tts_req_queue, ws_out_queue)),
        asyncio.create_task(tts_client_task(tts_req_queue, ws_out_queue, tts_voice)),
    ]

    async def receiver():
        try:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    print("Client disconnected.")
                    await audio_in_queue.put(None)
                    break
                if message.get("bytes") is not None:
                    await audio_in_queue.put(message["bytes"])
                elif message.get("text") is not None:
                    try:
                        payload = json.loads(message["text"])
                        if payload.get("type") == "user_text":
                            user_text = (payload.get("text") or "").strip()
                            if user_text:
                                await ws_out_queue.put(("text", json.dumps({"type": "user", "text": user_text})))
                                await llm_queue.put(user_text)
                    except json.JSONDecodeError:
                        pass
        except WebSocketDisconnect:
            print("Client disconnected.")
            await audio_in_queue.put(None)

    async def sender():
        """Dispatches both binary audio and text transcript messages."""
        try:
            while True:
                msg_type, data = await ws_out_queue.get()
                if msg_type == "binary":
                    await websocket.send_bytes(data)
                else:
                    await websocket.send_text(data)
        except Exception as e:
            print(f"Sender error: {e}")

    receiver_task = asyncio.create_task(receiver())
    sender_task = asyncio.create_task(sender())

    all_tasks = tasks + [receiver_task, sender_task]

    done, pending = await asyncio.wait(
        all_tasks,
        return_when=asyncio.FIRST_COMPLETED,
    )

    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    try:
        await websocket.close()
    except Exception:
        pass
    print("Cleaned up WebSocket connection and background tasks.")
