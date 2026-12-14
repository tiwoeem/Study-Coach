"""Hardened M:N Concurrency, Kokoro-82M, AuthN/RBAC, Frame-Cap & Resume Test Suite."""

import array
import asyncio
import json
import os
import re
import sys
import time
import uuid

import aiohttp
import websockets
from rich.console import Console
from rich.table import Table

console = Console()

BASE_HTTP = os.getenv("GATEWAY_HTTP_URL", "http://localhost:8000").rstrip("/")
BASE_WS = os.getenv("GATEWAY_WS_URL", "ws://localhost:8000/ws/audio")
METRICS_URL = os.getenv("GATEWAY_METRICS_URL", f"{BASE_HTTP}/metrics/")
NUM_CLIENTS = int(os.getenv("NUM_CLIENTS", "4"))
RESPONSE_TIMEOUT = int(os.getenv("RESPONSE_TIMEOUT", "120"))
STT_MODEL = os.getenv("LOAD_TEST_STT_MODEL", "small.en")
TTS_VOICE = os.getenv("LOAD_TEST_TTS_VOICE", "af_heart")

CHUNK_SIZE = 2048
CHUNK_INTERVAL = 0.064
SILENCE_DURATION = 1.5

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PCM_PATH = os.getenv(
    "TEST_PCM_PATH", os.path.join(_THIS_DIR, "test_payload.pcm")
)


def load_pcm_payload(path: str = DEFAULT_PCM_PATH) -> bytes:
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"Sample PCM payload not found at {path}. Provide TEST_PCM_PATH."
        )
    with open(path, "rb") as f:
        return f.read()


def downsample_24k_to_16k_pcm16(pcm_24k: bytes) -> bytes:
    """Linearly downsample 24 kHz signed 16-bit little-endian PCM to 16 kHz."""
    even_len = len(pcm_24k) - (len(pcm_24k) % 2)
    if even_len <= 0:
        return b""

    samples_in = array.array("h")
    samples_in.frombytes(pcm_24k[:even_len])
    if sys.byteorder != "little":
        samples_in.byteswap()

    in_count = len(samples_in)
    out_count = int(in_count / 1.5)
    if out_count <= 0:
        return b""

    samples_out = array.array("h")
    last_idx = in_count - 1
    for i in range(out_count):
        src_pos = i * 1.5
        lo = int(src_pos)
        hi = min(lo + 1, last_idx)
        frac = src_pos - lo
        val = int(round(samples_in[lo] * (1.0 - frac) + samples_in[hi] * frac))
        if val < -32768:
            val = -32768
        elif val > 32767:
            val = 32767
        samples_out.append(val)

    if sys.byteorder != "little":
        samples_out.byteswap()
    return samples_out.tobytes()


async def register_and_get_ticket(session: aiohttp.ClientSession, tag: str) -> tuple[str, str]:
    """Register an isolated tenant user (student role) and issue a single-use WS ticket."""
    email = f"loadtest_{tag}_{uuid.uuid4().hex[:8]}@voiceai.local"
    reg_payload = {
        "name": f"Load Client {tag}",
        "email": email,
        "password": "LoadTestPassword!2026",
    }
    async with session.post(f"{BASE_HTTP}/api/auth/register", json=reg_payload) as resp:
        resp.raise_for_status()
        reg_data = await resp.json()
    token = reg_data["access_token"]

    async with session.post(
        f"{BASE_HTTP}/api/auth/ws-ticket",
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        resp.raise_for_status()
        ticket_data = await resp.json()
    return token, ticket_data["ticket"]


async def synthesize_fallback_pcm(session: aiohttp.ClientSession) -> bytes:
    """Synthesize a 16 kHz speech payload via local Kokoro TTS when no .pcm fixture is present."""
    _, ticket = await register_and_get_ticket(session, "bootstrap")
    pcm_24k = bytearray()
    async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
        await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL}))
        await ws.send(
            json.dumps(
                {
                    "type": "user_text",
                    "text": "Hello, explain consistent hashing in distributed systems.",
                }
            )
        )
        deadline = time.time() + RESPONSE_TIMEOUT
        while time.time() < deadline:
            remaining = max(0.5, deadline - time.time())
            msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
            if isinstance(msg, bytes):
                pcm_24k.extend(msg)
            else:
                ev = json.loads(msg)
                if ev.get("type") == "tts_done":
                    break
                if ev.get("type") == "error":
                    raise RuntimeError(f"Fallback TTS failed: {ev.get('message')}")

    pcm_16k = downsample_24k_to_16k_pcm16(bytes(pcm_24k))
    if not pcm_16k:
        raise RuntimeError("Fallback TTS produced zero PCM audio bytes.")
    return pcm_16k


async def demo_or_register_ticket(session: aiohttp.ClientSession, role: str) -> tuple[str, str]:
    async with session.post(f"{BASE_HTTP}/api/auth/demo", json={"role": role}) as resp:
        if resp.status == 403 and role == "student":
            return await register_and_get_ticket(session, "fallback")
        resp.raise_for_status()
        data = await resp.json()
    token = data["access_token"]
    async with session.post(
        f"{BASE_HTTP}/api/auth/ws-ticket",
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        resp.raise_for_status()
        ticket_data = await resp.json()
    return token, ticket_data["ticket"]


async def simulate_normal_client(
    session: aiohttp.ClientSession,
    client_id: int,
    audio_bytes: bytes,
) -> dict:
    try:
        _, ticket = await register_and_get_ticket(session, str(client_id))
        ws_uri = f"{BASE_WS}?ticket={ticket}"

        async with websockets.connect(ws_uri) as ws:
            await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL}))

            for i in range(0, len(audio_bytes), CHUNK_SIZE):
                await ws.send(audio_bytes[i : i + CHUNK_SIZE])
                await asyncio.sleep(CHUNK_INTERVAL)

            silence_chunks = int(SILENCE_DURATION / CHUNK_INTERVAL)
            silence_payload = bytes(CHUNK_SIZE)
            silence_start = time.time()
            for _ in range(silence_chunks):
                await ws.send(silence_payload)
                await asyncio.sleep(CHUNK_INTERVAL)

            pcm_bytes = 0
            ttfa = None
            deadline = time.time() + RESPONSE_TIMEOUT
            while time.time() < deadline:
                remaining = max(0.5, deadline - time.time())
                msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                if isinstance(msg, bytes):
                    if ttfa is None:
                        ttfa = time.time() - silence_start
                    pcm_bytes += len(msg)
                else:
                    event = json.loads(msg)
                    if event.get("type") == "tts_done":
                        break
                    if event.get("type") == "error":
                        return {
                            "id": client_id,
                            "status": f"Failed: {event.get('message')}",
                            "rtt": 0,
                            "bytes_received": pcm_bytes,
                        }

            if pcm_bytes <= 0:
                return {
                    "id": client_id,
                    "status": "Failed: Zero PCM audio received",
                    "rtt": 0,
                    "bytes_received": 0,
                }

            return {
                "id": client_id,
                "status": "Success",
                "rtt": ttfa or (time.time() - silence_start),
                "bytes_received": pcm_bytes,
            }
    except Exception as exc:
        return {"id": client_id, "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_disconnect(session: aiohttp.ClientSession, audio_bytes: bytes) -> dict:
    try:
        _, ticket = await register_and_get_ticket(session, "disc")
        async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
            await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL}))
            for i in range(0, len(audio_bytes) // 2, CHUNK_SIZE):
                await ws.send(audio_bytes[i : i + CHUNK_SIZE])
                await asyncio.sleep(CHUNK_INTERVAL)
            return {"id": "Edge (Disconnect)", "status": "Success (Expected Drop)", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (Disconnect)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_malformed(session: aiohttp.ClientSession) -> dict:
    try:
        _, ticket = await register_and_get_ticket(session, "mal")
        async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
            await ws.send("NOT JSON")
            while True:
                await asyncio.wait_for(ws.recv(), timeout=3.0)
    except websockets.exceptions.ConnectionClosed as closed:
        if closed.code == 1003:
            return {"id": "Edge (Malformed)", "status": "Success (Closed 1003)", "rtt": 0, "bytes_received": 0}
        return {"id": "Edge (Malformed)", "status": f"Success (Closed {closed.code})", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (Malformed)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_silent(session: aiohttp.ClientSession) -> dict:
    try:
        _, ticket = await register_and_get_ticket(session, "sil")
        async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
            await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL}))
            silence_payload = bytes(CHUNK_SIZE)
            for _ in range(45):
                await ws.send(silence_payload)
                await asyncio.sleep(CHUNK_INTERVAL)
            return {"id": "Edge (Silent)", "status": "Success (No crash)", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (Silent)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_unauthenticated_ws() -> dict:
    try:
        async with websockets.connect(BASE_WS) as ws:
            while True:
                await asyncio.wait_for(ws.recv(), timeout=3.0)
    except websockets.exceptions.ConnectionClosed as closed:
        if closed.code == 1008:
            return {"id": "Edge (Unauth WS)", "status": "Success (Rejected 1008)", "rtt": 0, "bytes_received": 0}
        return {"id": "Edge (Unauth WS)", "status": f"Failed: Expected 1008, got {closed.code}", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (Unauth WS)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_rbac_forbidden(session: aiohttp.ClientSession) -> dict:
    try:
        _, ticket = await register_and_get_ticket(session, "rbac")
        got_rbac_error = False
        async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
            await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": "large-v3"}))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    if msg.get("code") == "RBAC_FORBIDDEN":
                        got_rbac_error = True
    except websockets.exceptions.ConnectionClosed as closed:
        if closed.code == 1008 and got_rbac_error:
            return {"id": "Edge (RBAC Model)", "status": "Success (Denied 1008)", "rtt": 0, "bytes_received": 0}
        return {"id": "Edge (RBAC Model)", "status": f"Failed: Expected 1008+RBAC, got {closed.code}", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (RBAC Model)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_oversized_frame(session: aiohttp.ClientSession) -> dict:
    """Binary frame > 16384 bytes must be rejected with FRAME_TOO_LARGE + close code 1009."""
    try:
        _, ticket = await register_and_get_ticket(session, "big")
        got_cap_error = False
        async with websockets.connect(f"{BASE_WS}?ticket={ticket}") as ws:
            await ws.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL}))
            await ws.send(bytes(32768))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    if msg.get("code") == "FRAME_TOO_LARGE":
                        got_cap_error = True
    except websockets.exceptions.ConnectionClosed as closed:
        if closed.code == 1009 and got_cap_error:
            return {"id": "Edge (Oversized 32KB)", "status": "Success (Closed 1009)", "rtt": 0, "bytes_received": 0}
        return {"id": "Edge (Oversized 32KB)", "status": f"Failed: Expected 1009, got {closed.code}", "rtt": 0, "bytes_received": 0}
    except Exception as exc:
        return {"id": "Edge (Oversized 32KB)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


async def simulate_edge_resume_and_cancel(session: aiohttp.ClientSession) -> dict:
    """Verify conversation persistence across WS reconnect + mid-turn interrupt CANCEL."""
    try:
        token, ticket1 = await register_and_get_ticket(session, "res")
        conv_id = None
        pcm_total = 0

        async with websockets.connect(f"{BASE_WS}?ticket={ticket1}") as ws1:
            await ws1.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL, "coach_mode": "interview"}))
            ready1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=5.0))
            conv_id = ready1["conversation_id"]

            # Turn 1: completes and persists
            await ws1.send(json.dumps({"type": "user_text", "text": "Explain consistent hashing"}))
            while True:
                msg = await asyncio.wait_for(ws1.recv(), timeout=RESPONSE_TIMEOUT)
                if isinstance(msg, bytes):
                    pcm_total += len(msg)
                else:
                    ev = json.loads(msg)
                    if ev.get("type") == "turn_metrics":
                        break

            # Turn 2: immediately interrupt (triggers CANCEL on worker)
            await ws1.send(json.dumps({"type": "user_text", "text": "Interrupt this turn immediately"}))
            await ws1.send(json.dumps({"type": "interrupt"}))
            got_int = False
            for _ in range(12):
                msg = await asyncio.wait_for(ws1.recv(), timeout=5.0)
                if isinstance(msg, str) and json.loads(msg).get("type") == "interrupted":
                    got_int = True
                    break
            if not got_int:
                return {"id": "Edge (Resume+Cancel)", "status": "Failed: No interrupted event", "rtt": 0, "bytes_received": pcm_total}

        # Reconnect with same conversation_id and verify hydrated history
        async with session.post(
            f"{BASE_HTTP}/api/auth/ws-ticket",
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            resp.raise_for_status()
            ticket2 = (await resp.json())["ticket"]

        async with websockets.connect(f"{BASE_WS}?ticket={ticket2}") as ws2:
            await ws2.send(json.dumps({"tts_voice": TTS_VOICE, "stt_model": STT_MODEL, "conversation_id": conv_id}))
            ready2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=5.0))
            hist = ready2.get("history", [])
            if len(hist) < 2 or hist[0].get("content") != "Explain consistent hashing":
                return {"id": "Edge (Resume+Cancel)", "status": f"Failed: History missing ({len(hist)})", "rtt": 0, "bytes_received": pcm_total}

        return {"id": "Edge (Resume+Cancel)", "status": "Success (Persisted+Cancel)", "rtt": 0, "bytes_received": pcm_total}
    except Exception as exc:
        return {"id": "Edge (Resume+Cancel)", "status": f"Failed: {repr(exc)}", "rtt": 0, "bytes_received": 0}


def parse_prometheus(text: str, metric_name: str) -> float:
    sum_match = re.search(rf"^{metric_name}_sum\s+([\d\.eE+-]+)", text, re.MULTILINE)
    count_match = re.search(rf"^{metric_name}_count\s+([\d\.eE+-]+)", text, re.MULTILINE)
    if sum_match and count_match:
        s = float(sum_match.group(1))
        c = float(count_match.group(1))
        return s / c if c > 0 else 0.0
    return 0.0


async def fetch_metrics(session: aiohttp.ClientSession) -> None:
    try:
        headers = {}
        metrics_tok = os.getenv("METRICS_BEARER_TOKEN", "").strip()
        if metrics_tok:
            headers["Authorization"] = f"Bearer {metrics_tok}"
        else:
            async with session.post(f"{BASE_HTTP}/api/auth/demo", json={"role": "admin"}) as resp:
                if resp.status == 403:
                    console.print("[yellow]Skipping /metrics/ scrape (ENABLE_DEMO_AUTH=false and METRICS_BEARER_TOKEN unset).[/yellow]")
                    return
                resp.raise_for_status()
                headers["Authorization"] = f"Bearer {(await resp.json())['access_token']}"

        async with session.get(METRICS_URL, headers=headers) as resp:
            resp.raise_for_status()
            text = await resp.text()

        vad = parse_prometheus(text, "voiceai_vad_processing_seconds")
        stt = parse_prometheus(text, "voiceai_stt_processing_seconds")
        stt_inf = parse_prometheus(text, "voiceai_stt_inference_seconds")
        llm = parse_prometheus(text, "voiceai_llm_ttft_seconds")
        tts = parse_prometheus(text, "voiceai_tts_processing_seconds")
        tts_inf = parse_prometheus(text, "voiceai_tts_inference_seconds")
        ttfa = parse_prometheus(text, "voiceai_e2e_ttfa_seconds")

        table = Table(title="Gateway Metrics Summary (Admin Authenticated)")
        table.add_column("Pipeline Stage", style="cyan")
        table.add_column("Average Latency", style="magenta")

        table.add_row("Shared Silero ONNX VAD (frame)", f"{(vad * 1000):.2f} ms")
        table.add_row("Local Faster-Whisper STT (RTT / Infer)", f"{stt:.2f}s / {stt_inf:.2f}s")
        table.add_row("LLM Time-To-First-Token", f"{(llm * 1000):.0f} ms")
        table.add_row("Local Kokoro-82M TTS (RTT / Infer)", f"{tts:.2f}s / {tts_inf:.2f}s")
        table.add_row("End-to-End TTFA", f"{ttfa:.2f} s")

        console.print(table)
    except Exception as exc:
        console.print(f"[red]Failed to fetch admin metrics: {repr(exc)}[/red]")


async def main() -> None:
    console.print("[bold green]Starting Hardened M:N Load & Security Test Suite...[/bold green]")

    connector = aiohttp.TCPConnector(limit=max(24, NUM_CLIENTS * 2))
    async with aiohttp.ClientSession(connector=connector) as session:
        if os.path.isfile(DEFAULT_PCM_PATH) or os.getenv("TEST_PCM_PATH"):
            audio_bytes = load_pcm_payload()
            console.print(
                f"Loaded local PCM payload ({len(audio_bytes)} bytes, {len(audio_bytes)/32000:.2f}s)."
            )
        else:
            console.print(
                f"[yellow]Sample PCM payload not found at {DEFAULT_PCM_PATH}; synthesizing fallback speech via Kokoro TTS...[/yellow]"
            )
            audio_bytes = await synthesize_fallback_pcm(session)
            console.print(
                f"Synthesized fallback PCM payload ({len(audio_bytes)} bytes, {len(audio_bytes)/32000:.2f}s)."
            )

        tasks = [
            simulate_normal_client(session, i, audio_bytes)
            for i in range(1, NUM_CLIENTS + 1)
        ]
        tasks.extend(
            [
                simulate_edge_disconnect(session, audio_bytes),
                simulate_edge_malformed(session),
                simulate_edge_silent(session),
                simulate_edge_unauthenticated_ws(),
                simulate_edge_rbac_forbidden(session),
                simulate_edge_oversized_frame(session),
                simulate_edge_resume_and_cancel(session),
            ]
        )

        console.print(f"Launching {len(tasks)} concurrent WebSocket tasks...")
        results = await asyncio.gather(*tasks)

        table = Table(title="Client, Backpressure & Security Verification Results")
        table.add_column("Case", style="cyan")
        table.add_column("Status", style="green")
        table.add_column("TTFA", justify="right")
        table.add_column("Kokoro PCM Bytes", justify="right")

        failures = 0
        for r in results:
            ok = "Success" in r["status"]
            if not ok:
                failures += 1
            color = "green" if ok else "red"
            rtt_str = f"{r['rtt']:.2f}s" if r["rtt"] > 0 else "-"
            table.add_row(
                str(r["id"]),
                f"[{color}]{r['status']}[/{color}]",
                rtt_str,
                str(r["bytes_received"]),
            )

        console.print(table)
        console.print("\nFetching final Prometheus metrics...")
        await fetch_metrics(session)

    if failures:
        console.print(f"[bold red]{failures} test case(s) failed![/bold red]")
        raise SystemExit(1)

    console.print("[bold green]All Load, Backpressure & Security Tests Passed![/bold green]")


if __name__ == "__main__":
    asyncio.run(main())
