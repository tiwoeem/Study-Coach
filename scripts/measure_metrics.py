"""Single-turn End-to-End Latency & Prometheus Profiler (Authenticated)."""

import argparse
import asyncio
import json
import os
import re
import time
import uuid

import aiohttp
import miniaudio
import websockets
from rich.console import Console
from rich.table import Table

console = Console()

BASE_HTTP = os.getenv("GATEWAY_HTTP_URL", "http://localhost:8000").rstrip("/")
WS_URI = os.getenv("GATEWAY_WS_URL", "ws://localhost:8000/ws/audio")
METRICS_URL = os.getenv("GATEWAY_METRICS_URL", f"{BASE_HTTP}/metrics/")
CHUNK_SIZE = 2048
CHUNK_INTERVAL = 0.064
SILENCE_DURATION = 1.5


def read_and_convert_audio(filepath: str) -> bytes:
    try:
        if filepath.lower().endswith((".pcm", ".raw")):
            with open(filepath, "rb") as f:
                return f.read()

        decoded = miniaudio.decode_file(
            filepath,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=16000,
        )
        return decoded.samples.tobytes()
    except Exception as exc:
        console.print(f"[red]Error reading audio file: {exc}[/red]")
        raise SystemExit(1) from exc


def parse_prometheus(text: str, metric_name: str) -> float:
    sum_match = re.search(rf"^{metric_name}_sum\s+([\d\.eE+-]+)", text, re.MULTILINE)
    count_match = re.search(rf"^{metric_name}_count\s+([\d\.eE+-]+)", text, re.MULTILINE)
    if sum_match and count_match:
        s = float(sum_match.group(1))
        c = float(count_match.group(1))
        return s / c if c > 0 else 0.0
    return 0.0


async def get_auth(session: aiohttp.ClientSession) -> tuple[str, str, bool]:
    """Authenticate as startup admin or fall back to registering a student user."""
    is_admin = True
    admin_email = os.getenv("ADMIN_BOOTSTRAP_EMAIL", "admin@studycoach.local").strip()
    admin_pw = os.getenv("ADMIN_BOOTSTRAP_PASSWORD", "StudyCoachAdmin!2026").strip()
    async with session.post(
        f"{BASE_HTTP}/api/auth/login",
        json={"email": admin_email, "password": admin_pw},
    ) as resp:
        if resp.status == 401:
            is_admin = False
            reg = {
                "name": "Profiler Client",
                "email": f"prof_{uuid.uuid4().hex[:8]}@voiceai.local",
                "password": "ProfilerPassword!2026",
            }
            async with session.post(f"{BASE_HTTP}/api/auth/register", json=reg) as r2:
                r2.raise_for_status()
                token = (await r2.json())["access_token"]
        else:
            resp.raise_for_status()
            token = (await resp.json())["access_token"]

    async with session.post(
        f"{BASE_HTTP}/api/auth/ws-ticket",
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        resp.raise_for_status()
        ticket = (await resp.json())["ticket"]
    return token, ticket, is_admin


async def fetch_metrics(session: aiohttp.ClientSession, token: str, is_admin: bool) -> None:
    metrics_tok = os.getenv("METRICS_BEARER_TOKEN", "").strip()
    if not is_admin and not metrics_tok:
        console.print("[yellow]Skipping /metrics/ scrape (admin or METRICS_BEARER_TOKEN required).[/yellow]")
        return
    try:
        hdr_tok = metrics_tok or token
        async with session.get(
            METRICS_URL, headers={"Authorization": f"Bearer {hdr_tok}"}
        ) as resp:
            resp.raise_for_status()
            text = await resp.text()

        vad = parse_prometheus(text, "voiceai_vad_processing_seconds")
        stt = parse_prometheus(text, "voiceai_stt_processing_seconds")
        stt_inf = parse_prometheus(text, "voiceai_stt_inference_seconds")
        llm = parse_prometheus(text, "voiceai_llm_ttft_seconds")
        tts = parse_prometheus(text, "voiceai_tts_processing_seconds")
        tts_inf = parse_prometheus(text, "voiceai_tts_inference_seconds")
        ttfa = parse_prometheus(text, "voiceai_e2e_ttfa_seconds")

        table = Table(title="Prometheus Metrics Summary")
        table.add_column("Pipeline Stage", style="cyan")
        table.add_column("Average Latency", style="magenta")

        table.add_row("Shared Silero ONNX VAD (frame)", f"{(vad * 1000):.2f} ms")
        table.add_row("Local Faster-Whisper STT (RTT / Infer)", f"{stt:.2f}s / {stt_inf:.2f}s")
        table.add_row("LLM Time-To-First-Token (TTFT)", f"{(llm * 1000):.0f} ms")
        table.add_row("Local Kokoro-82M TTS (RTT / Infer)", f"{tts:.2f}s / {tts_inf:.2f}s")
        table.add_row("End-to-End TTFA", f"{ttfa:.2f} s")

        console.print(table)
    except Exception as exc:
        console.print(f"[red]Failed to fetch metrics: {repr(exc)}[/red]")


async def measure_single_client(audio_bytes: bytes, ticket: str, model: str, voice: str) -> None:
    try:
        async with websockets.connect(f"{WS_URI}?ticket={ticket}") as ws:
            await ws.send(json.dumps({"tts_voice": voice, "stt_model": model}))

            console.print("[cyan]Streaming audio chunks to Gateway...[/cyan]")
            for i in range(0, len(audio_bytes), CHUNK_SIZE):
                await ws.send(audio_bytes[i : i + CHUNK_SIZE])
                await asyncio.sleep(CHUNK_INTERVAL)

            console.print("[cyan]Streaming trailing silence to trigger Silero ONNX VAD...[/cyan]")
            silence_chunks = int(SILENCE_DURATION / CHUNK_INTERVAL)
            silence_payload = bytes(CHUNK_SIZE)
            silence_start = time.time()
            for _ in range(silence_chunks):
                await ws.send(silence_payload)
                await asyncio.sleep(CHUNK_INTERVAL)

            console.print("[cyan]Waiting for local STT -> LLM -> local Kokoro-82M PCM...[/cyan]")
            pcm_bytes = 0
            ttfa = None
            ai_text = []
            turn_metrics = None

            while True:
                msg = await asyncio.wait_for(ws.recv(), timeout=60.0)
                if isinstance(msg, bytes):
                    if ttfa is None:
                        ttfa = time.time() - silence_start
                    pcm_bytes += len(msg)
                else:
                    event = json.loads(msg)
                    etype = event.get("type")
                    if etype == "user":
                        console.print(f"[bold blue]Transcript:[/bold blue] {event.get('text')}")
                    elif etype == "ai_delta":
                        ai_text.append(event.get("text", ""))
                    elif etype == "turn_metrics":
                        turn_metrics = event
                    elif etype == "tts_done":
                        break
                    elif etype == "error":
                        console.print(f"[red]Pipeline error: {event.get('message')}[/red]")
                        break

            total_rtt = time.time() - silence_start
            console.print(f"[bold green]Coach Reply:[/bold green] {''.join(ai_text).strip()}")
            console.print(
                f"[bold green]Success![/bold green] Received {pcm_bytes} bytes of 24kHz local Kokoro-82M PCM."
            )
            console.print(
                f"[bold yellow]Time To First Audio (since silence): {(ttfa or total_rtt):.2f}s | Full Turn: {total_rtt:.2f}s[/bold yellow]"
            )
            if turn_metrics:
                console.print(f"[dim]Gateway turn_metrics: {json.dumps(turn_metrics)}[/dim]\n")
    except Exception as exc:
        console.print(f"[red]Failed during WebSocket interaction: {repr(exc)}[/red]")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Measure latency from a sample audio file.")
    parser.add_argument("audio_file", type=str, help="Path to sample audio (.pcm, .wav, .mp3)")
    parser.add_argument("--model", type=str, default="small.en", help="Whisper STT model")
    parser.add_argument("--voice", type=str, default="af_heart", help="Kokoro-82M voice ID")
    args = parser.parse_args()

    console.print(f"[bold green]Starting Metrics Measurement on {args.audio_file}[/bold green]")
    audio_bytes = read_and_convert_audio(args.audio_file)
    console.print(f"Loaded {len(audio_bytes)} bytes of 16kHz PCM audio.")

    async with aiohttp.ClientSession() as session:
        token, ticket, is_admin = await get_auth(session)
        await measure_single_client(audio_bytes, ticket, args.model, args.voice)
        console.print("Fetching Prometheus metrics...")
        await fetch_metrics(session, token, is_admin)


if __name__ == "__main__":
    asyncio.run(main())
