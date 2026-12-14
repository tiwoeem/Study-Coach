"""Interactive Terminal Voice Client (Authenticated via Gateway JWT + WS Ticket)."""

import asyncio
import json
import os
import queue
import signal
import sys
import threading
import time
import urllib.request

import pyaudio
import websockets

FORMAT = pyaudio.paInt16
CHANNELS = 1
IN_RATE = 16000
OUT_RATE = 24000
CHUNK = 2048

DEFAULT_TTS_VOICE = "af_heart"
DEFAULT_STT_MODEL = "small.en"
MIC_COOLDOWN_SEC = 0.3

BASE_HTTP = os.getenv("GATEWAY_HTTP_URL", "http://localhost:8000").rstrip("/")
BASE_WS = os.getenv("GATEWAY_WS_URL", "ws://localhost:8000/ws/audio")

mic_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=100)
speaker_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=200)
shutdown_event = threading.Event()
is_playing = threading.Event()
last_playback_time = 0.0
playback_lock = threading.Lock()


def acquire_ws_ticket(email: str | None = None, password: str | None = None) -> str:
    """Authenticate against the Gateway and request a single-use WS ticket."""
    login_email = email or os.getenv("VOICEAI_EMAIL") or os.getenv("ADMIN_BOOTSTRAP_EMAIL", "admin@studycoach.local")
    login_pw = password or os.getenv("VOICEAI_PASSWORD") or os.getenv("ADMIN_BOOTSTRAP_PASSWORD", "StudyCoachAdmin!2026")
    login_req = urllib.request.Request(
        f"{BASE_HTTP}/api/auth/login",
        data=json.dumps({"email": login_email, "password": login_pw}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(login_req, timeout=10) as resp:
        token = json.loads(resp.read().decode("utf-8"))["access_token"]

    ticket_req = urllib.request.Request(
        f"{BASE_HTTP}/api/auth/ws-ticket",
        data=b"",
        headers={"Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(ticket_req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))["ticket"]


def mic_thread_fn(stream_in):
    global last_playback_time
    print("[Mic Thread] Recording started.")
    try:
        while not shutdown_event.is_set():
            try:
                data = stream_in.read(CHUNK, exception_on_overflow=False)
                if is_playing.is_set():
                    continue
                with playback_lock:
                    if time.monotonic() - last_playback_time < MIC_COOLDOWN_SEC:
                        continue
                mic_queue.put_nowait(data)
            except queue.Full:
                pass
            except OSError:
                break
            except Exception as exc:
                print(f"[Mic Thread] Error: {exc}")
                break
    finally:
        print("[Mic Thread] Stopped.")


def speaker_thread_fn(stream_out):
    global last_playback_time
    print("[Speaker Thread] Playback started.")
    try:
        while not shutdown_event.is_set():
            try:
                data = speaker_queue.get(timeout=0.1)
                is_playing.set()
                stream_out.write(data)
                if speaker_queue.empty():
                    is_playing.clear()
                    with playback_lock:
                        last_playback_time = time.monotonic()
            except queue.Empty:
                if is_playing.is_set():
                    is_playing.clear()
                    with playback_lock:
                        last_playback_time = time.monotonic()
                continue
            except OSError:
                break
            except Exception as exc:
                print(f"[Speaker Thread] Error: {exc}")
                break
    finally:
        is_playing.clear()
        print("[Speaker Thread] Stopped.")


async def websocket_loop(tts_voice: str, stt_model: str, coach_mode: str):
    try:
        ticket = acquire_ws_ticket()
    except Exception as exc:
        print(f"ERROR: Could not authenticate with Gateway at {BASE_HTTP}: {exc}")
        shutdown_event.set()
        return

    uri = f"{BASE_WS}?ticket={ticket}"
    print(f"Connecting to {BASE_WS} (single-use ticket)...")

    try:
        async with websockets.connect(uri) as ws:
            config = json.dumps(
                {
                    "tts_voice": tts_voice,
                    "stt_model": stt_model,
                    "coach_mode": coach_mode,
                }
            )
            await ws.send(config)
            print(f"Connected! Voice: {tts_voice} | STT: {stt_model} | Mode: {coach_mode}")
            print("Start speaking...\n")

            async def sender():
                while not shutdown_event.is_set():
                    try:
                        data = mic_queue.get_nowait()
                        await ws.send(data)
                    except queue.Empty:
                        await asyncio.sleep(0.01)
                    except websockets.exceptions.ConnectionClosed:
                        print("Server closed connection (sender).")
                        shutdown_event.set()
                        break

            async def receiver():
                while not shutdown_event.is_set():
                    try:
                        data = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        if isinstance(data, str):
                            try:
                                msg = json.loads(data)
                                mtype = msg.get("type")
                                if mtype == "vad_triggered":
                                    print("\n[VAD] Silence detected. Processing speech...")
                                elif mtype == "user":
                                    print(f"[You]: {msg['text']}")
                                elif mtype == "ai_delta":
                                    sys.stdout.write(msg["text"])
                                    sys.stdout.flush()
                                elif mtype == "ai_done":
                                    print("\n[VAD] Listening...")
                                elif mtype == "error":
                                    print(f"\n[Error]: {msg.get('message')}")
                            except json.JSONDecodeError:
                                pass
                        else:
                            speaker_queue.put(data, timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    except queue.Full:
                        pass
                    except websockets.exceptions.ConnectionClosed:
                        print("\nServer closed connection.")
                        shutdown_event.set()
                        break

            await asyncio.gather(sender(), receiver())

    except ConnectionRefusedError:
        print("ERROR: Could not connect. Is uvicorn running on localhost:8000?")
    except Exception as exc:
        print(f"Connection error: {exc}")
    finally:
        shutdown_event.set()


def main():
    import inquirer

    questions = [
        inquirer.List(
            "mode",
            message="Select Coaching Mode",
            choices=["interview", "socratic", "concept", "quiz"],
            default="interview",
        ),
        inquirer.List(
            "model",
            message="Select Local STT Model (student allows <= small.en)",
            choices=[
                "tiny.en",
                "base.en",
                "small.en",
                "medium.en",
                "distil-large-v3",
                "large-v3",
            ],
            default=DEFAULT_STT_MODEL,
        ),
        inquirer.List(
            "voice",
            message="Select Local Kokoro-82M Neural Voice",
            choices=[
                "af_heart (US Female - Warm)",
                "af_bella (US Female - Crisp)",
                "af_sarah (US Female - Calm)",
                "am_fenrir (US Male - Focused)",
                "am_michael (US Male - Natural)",
                "bf_emma (UK Female - Articulate)",
                "bm_george (UK Male - Authoritative)",
            ],
            default="af_heart (US Female - Warm)",
        ),
    ]
    answers = inquirer.prompt(questions)
    if not answers:
        print("Cancelled.")
        return

    selected_mode = answers["mode"]
    selected_model = answers["model"]
    selected_voice = answers["voice"].split(" ")[0]

    def handle_signal(sig, frame):
        print("\nShutting down...")
        shutdown_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    p = pyaudio.PyAudio()
    try:
        stream_in = p.open(
            format=FORMAT,
            channels=CHANNELS,
            rate=IN_RATE,
            input=True,
            frames_per_buffer=CHUNK,
        )
        stream_out = p.open(
            format=FORMAT,
            channels=CHANNELS,
            rate=OUT_RATE,
            output=True,
        )
    except Exception as exc:
        print(f"Failed to open audio devices: {exc}")
        p.terminate()
        return

    mic = threading.Thread(target=mic_thread_fn, args=(stream_in,), daemon=True)
    speaker = threading.Thread(target=speaker_thread_fn, args=(stream_out,), daemon=True)
    mic.start()
    speaker.start()

    try:
        asyncio.run(websocket_loop(selected_voice, selected_model, selected_mode))
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_event.set()
        mic.join(timeout=2)
        speaker.join(timeout=2)
        stream_in.stop_stream()
        stream_in.close()
        stream_out.stop_stream()
        stream_out.close()
        p.terminate()
        print("Exited cleanly.")


if __name__ == "__main__":
    main()
