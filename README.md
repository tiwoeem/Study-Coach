# Study Voice Coach — Scalable Voice AI Pipeline

[![CI — Build, Boot & Test](https://github.com/tiwoeeeem/study-coach/actions/workflows/ci.yml/badge.svg)](https://github.com/tiwoeeeem/study-coach/actions/workflows/ci.yml)

An ultra-low-latency, concurrent **Speech-to-Speech AI Study Coach** built on a decoupled **Many-to-Few (M:N) microservices architecture** with live **Prometheus observability**.

---

## Key Highlights

- **M:N Worker Decoupling & CurveZMQ + ZAP Security (`REQ`/`ROUTER`)**: Lightweight FastAPI WebSocket connections are decoupled from heavy ML inference over ZeroMQ. All gateway-to-worker traffic (`5555`, `5556`) uses **Curve25519 end-to-end encryption (CurveZMQ)** and **ZAP mutual authentication**, rejecting unauthorized or plaintext TCP peers while keeping `faster-whisper` models warm in `model_cache` across disconnects.
- **Per-Connection Silero VAD Isolation**: The gateway loads Silero VAD (~2.08 MB) once from disk at startup and clones an isolated instance (`copy.deepcopy(vad_model)`) along with a per-connection chunking state machine for each WebSocket so concurrent streams never corrupt each other's in-place recurrent `_state`/`_context` tensors (freed automatically when the client disconnects).
- **Real-Time Clause Streaming**: Tokens stream from Groq (`openai/gpt-oss-20b` by default) to both the browser chat transcript (`ai_delta`) and the `edge-tts` worker clause-by-clause on sentence punctuation, cutting time-to-first-audio.
- **WebAudio React 19 UI**: Hardware-native `AudioContext` capture downsampled to 16 kHz PCM, coalesced 24 kHz TTS playback, live canvas waveform visualizer, mic mute toggle, starter prompts, and inline text-prompt fallback.
- **Prometheus Observability Dashboard (`/dashboard`)**: Dark glassmorphism telemetry UI displaying `p50`/`p95` latency quantiles, stage latency breakdown, live histogram bucket distributions, gateway RAM/CPU, and per-turn interaction logs.

---

## Project Structure

```text
voice-ai/
├── backend/                      # Core FastAPI Gateway & ZeroMQ Workers
│   ├── __init__.py
│   ├── gateway_service.py        # FastAPI WebSocket Gateway + Silero VAD + Groq LLM
│   ├── stt_worker.py             # ZeroMQ ROUTER Worker (Faster-Whisper + CurveZMQ/ZAP)
│   ├── tts_worker.py             # ZeroMQ ROUTER Worker (Edge-TTS + CurveZMQ/ZAP)
│   ├── zmq_security.py           # Curve25519 (CurveZMQ) & ZAP Mutual Auth Helpers
│   └── dashboard.html            # Live Prometheus Observability Dashboard
├── frontend/                     # React 19 + Vite Web Application
│   ├── src/
│   │   ├── components/
│   │   │   ├── SetupScreen.jsx   # Voice/STT model picker + live /api/health checks
│   │   │   └── SessionScreen.jsx # Live voice/text chat + waveform + mute controls
│   │   ├── hooks/
│   │   │   └── useAudioSession.js
│   │   ├── App.jsx
│   │   ├── index.css
│   │   └── main.jsx
│   ├── index.html
│   ├── package.json
│   └── vite.config.js            # Dev proxy for /ws, /api, /metrics, /dashboard
├── scripts/                      # CLI Client, Load Testing & Benchmarking Tools
│   ├── client.py                 # Interactive Terminal Voice Client (PyAudio)
│   ├── load_test.py              # M:N Concurrency & Edge-Case Load Tester
│   ├── measure_metrics.py        # Single-Turn E2E Latency & Prometheus Profiler
│   ├── generate_zmq_keys.py      # Provision Curve25519 Keypairs & VM Env Vars
│   ├── test_stt.py               # ZeroMQ STT Worker Smoke Test (CurveZMQ)
│   └── test_payload.pcm          # Sample 16kHz 16-bit Mono PCM Audio Payload
├── docker/                       # Container Definitions & Scoped Requirements
│   ├── Dockerfile.gateway
│   ├── Dockerfile.stt
│   ├── Dockerfile.tts
│   ├── requirements.gateway.txt
│   ├── requirements.stt.txt
│   ├── requirements.tts.txt
│   └── requirements.test.txt
├── demo/                         # Demo Screen Recording & Links
├── .github/workflows/ci.yml      # GitHub Actions CI Pipeline
├── .env.example                  # Environment Variable Template
├── docker-compose.yml            # Multi-Container Docker Compose Config
├── requirements.txt              # Unified Local Python Dependencies
├── start.sh                      # One-Command Local Stack Launcher
└── README.md
```

---

## Architecture & Data Flow

```text
Browser (React + WebAudio)
   │  16kHz PCM audio chunks (or JSON user_text) over WebSocket (/ws/audio)
   ▼
FastAPI Gateway (backend/gateway_service.py :8000)
   ├──► Silero VAD (per-connection deepcopy + chunking state machine) ──► emits vad_triggered
   │       │
   │       ▼ CurveZMQ + ZAP (ZeroMQ REQ -> ROUTER, tcp://localhost:5555)
   ├──► STT Worker (backend/stt_worker.py) ──► Faster-Whisper (shared warm model_cache)
   │       │
   │       ▼
   ├──► Groq LLM Streaming (openai/gpt-oss-20b) ──► streams ai_delta tokens
   │       │
   │       ▼ clause split [.!?] -> CurveZMQ + ZAP (REQ -> ROUTER, tcp://localhost:5556)
   ├──► TTS Worker (backend/tts_worker.py) ──► Edge-TTS / macOS say (24kHz PCM)
   │       │
   │       ▼ binary PCM frames + tts_done
   └──► Browser Speaker Playback & Prometheus /metrics/
```

### Model Lifecycle & Memory Behavior

- **Silero VAD ([backend/gateway_service.py](backend/gateway_service.py))**: The base TorchScript model (~2.08 MB) is loaded once at gateway startup into `vad_model`. Because Silero's TorchScript `forward()` mutates `_state` and `_context` in place on the model instance, each WebSocket connection creates its own `copy.deepcopy(vad_model)` (~2.08 MB) plus local chunking counters (`is_speaking`, `silence_frames`, `speech_frames`). When the client disconnects, the per-connection copy is garbage-collected while the master `vad_model` stays in RAM.
- **Faster-Whisper STT ([backend/stt_worker.py](backend/stt_worker.py))**: Runs in a separate ZeroMQ `ROUTER` worker process. Heavy Whisper models (`small.en`, `distil-large-v3`, etc.) are loaded on demand into a shared process-wide `model_cache` dictionary and are **never** duplicated per WebSocket connection or unloaded when clients disconnect.

---

## Quick Start

### Prerequisites

- **Python 3.12** & **Node.js 20+**
- **Groq API Key** (free at [console.groq.com](https://console.groq.com), or use `dummy` for mock LLM testing)

### 1. Initial Setup (One-Time)

```bash
# 1. Create and activate Python virtual environment
python3 -m venv venv
source venv/bin/activate

# 2. Install Python dependencies
pip install -r requirements.txt

# 3. Install frontend dependencies and build the React bundle
npm --prefix frontend install
npm --prefix frontend run build

# 4. Configure environment variables
cp .env.example .env
# Edit .env and set GROQ_API_KEY="your-actual-groq-key"
```

---

### 2. Run the Full Stack

#### Option A: One-Command Launch (Recommended for Demos)

Runs the STT worker, TTS worker, and FastAPI Gateway together and cleans up workers on `Ctrl+C`:

```bash
./start.sh
```

#### Option B: Manual Multi-Terminal Setup (Best for Live Debugging / Logs)

Run each service in a separate terminal from the project root:

```bash
# Terminal 1 — Speech-to-Text Worker (ZeroMQ :5555)
./venv/bin/python backend/stt_worker.py --workers 4 --precision int8

# Terminal 2 — Text-to-Speech Worker (ZeroMQ :5556)
./venv/bin/python backend/tts_worker.py

# Terminal 3 — FastAPI Gateway + Built Frontend + Dashboard (:8000)
./venv/bin/uvicorn backend.gateway_service:app --host 0.0.0.0 --port 8000
```

> **Optional Frontend Hot-Reload (Development)**: If you want Vite HMR while editing React files, keep Terminal 1–3 running and start a 4th terminal:
> ```bash
> npm --prefix frontend run dev
> ```
> Vite proxies `/ws`, `/api`, `/metrics`, and `/dashboard` to `http://localhost:8000` automatically. Open `http://localhost:5173`.

#### Option C: Docker Compose

```bash
cp .env.example .env
# Set GROQ_API_KEY in .env (or export GROQ_API_KEY="dummy" for mock LLM tests)
docker compose up --build
```

Stop containers with:

```bash
docker compose down
```

---

## Endpoints & UI

| Endpoint | Purpose |
| :--- | :--- |
| `http://localhost:8000/` | **Study Coach Web UI** (Setup screen + live voice/text session) |
| `http://localhost:8000/dashboard` | **Prometheus Observability Dashboard** (KPIs, p50/p95, histograms, turn logs) |
| `http://localhost:8000/api/health` | **JSON Health Check** (Gateway, VAD, Groq config, STT & TTS worker TCP probes) |
| `http://localhost:8000/metrics/` | **Raw Prometheus Scrape Endpoint** |
| `ws://localhost:8000/ws/audio` | **Bidirectional Audio & Event WebSocket** |

---

## CLI Client, Load Testing & Benchmarks

Run from the project root while the workers and gateway are up:

```bash
# Interactive terminal voice client (requires PyAudio & microphone)
./venv/bin/python scripts/client.py

# Concurrent M:N load & edge-case test suite (8 clients + disconnect/malformed/silent edge cases)
./venv/bin/python scripts/load_test.py

# Single-turn end-to-end latency & Prometheus report using sample PCM audio
./venv/bin/python scripts/measure_metrics.py scripts/test_payload.pcm

# Direct ZeroMQ STT worker smoke test
./venv/bin/python scripts/test_stt.py
```

---

## Multi-VM Deployment & ZeroMQ Security (CurveZMQ + ZAP)

When the Gateway, STT Worker, and TTS Worker are deployed across separate VMs or untrusted networks, all ZeroMQ TCP traffic (`5555` / `5556`) is protected by **Curve25519 mutual authentication and encryption** ([backend/zmq_security.py](backend/zmq_security.py)):

1. **Transport Encryption (CurveZMQ)**: Every `ROUTER` socket (`CURVE_SERVER=True`) and `REQ` socket (`CURVE_PUBLICKEY`, `CURVE_SECRETKEY`, `CURVE_SERVERKEY`) performs an elliptic-curve Diffie-Hellman handshake, encrypting all audio frames and transcripts in transit.
2. **Peer Authorization (ZAP)**: Both workers run `AsyncioAuthenticator` bound to `inproc://zeromq.zap.01`. During the handshake, libzmq sends the client's public key to ZAP; any peer that is plaintext or presents a key not listed in `ZMQ_AUTHORIZED_CLIENT_KEYS` (or `certs/authorized_clients/`) is rejected immediately before reaching application handlers.

### Provisioning Keys Across Separate VMs

1. Run the key generator on a trusted machine:
   ```bash
   ./venv/bin/python scripts/generate_zmq_keys.py --force
   ```
   This writes local certificate files under `certs/` (gitignored) and prints ready-to-copy environment variables.

2. **STT / TTS Worker VM(s)** — configure the server keypair and allowed client key(s):
   ```env
   ZMQ_SERVER_PUBLIC_KEY=<generated-server-public-key>
   ZMQ_SERVER_SECRET_KEY=<generated-server-secret-key>
   ZMQ_AUTHORIZED_CLIENT_KEYS=<comma-separated-gateway-client-public-keys>
   ```

3. **Gateway VM** — configure its own client identity and pin the worker server public key:
   ```env
   GROQ_API_KEY=<your-groq-key>
   ZMQ_CLIENT_PUBLIC_KEY=<generated-client-public-key>
   ZMQ_CLIENT_SECRET_KEY=<generated-client-secret-key>
   ZMQ_SERVER_PUBLIC_KEY=<generated-server-public-key>
   STT_WORKER_ADDR=tcp://<STT_VM_IP>:5555
   TTS_WORKER_ADDR=tcp://<TTS_VM_IP>:5556
   ```

> **Local Single-Machine Mode**: If `ZMQ_*` environment variables are not set, the Gateway and Workers automatically generate and lock a shared local keypair in `certs/` on startup—no manual setup required.

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GROQ_API_KEY` | `""` | Required for live Groq LLM responses (set `"dummy"` for offline/CI mock responses) |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Groq chat completion model ID |
| `STT_WORKER_ADDR` | `tcp://localhost:5555` | ZeroMQ address for the STT worker (`tcp://stt-worker:5555` in Docker) |
| `TTS_WORKER_ADDR` | `tcp://localhost:5556` | ZeroMQ address for the TTS worker (`tcp://tts-worker:5556` in Docker) |
| `ZMQ_SERVER_PUBLIC_KEY` | Auto (`certs/`) | 40-char Z85 Curve25519 public key for STT/TTS `ROUTER` workers (pinned by Gateway) |
| `ZMQ_SERVER_SECRET_KEY` | Auto (`certs/`) | 40-char Z85 Curve25519 secret key for STT/TTS `ROUTER` workers |
| `ZMQ_CLIENT_PUBLIC_KEY` | Auto (`certs/`) | 40-char Z85 Curve25519 public key for Gateway `REQ` sockets |
| `ZMQ_CLIENT_SECRET_KEY` | Auto (`certs/`) | 40-char Z85 Curve25519 secret key for Gateway `REQ` sockets |
| `ZMQ_AUTHORIZED_CLIENT_KEYS` | `ZMQ_CLIENT_PUBLIC_KEY` | Comma-separated allowed client Z85 public keys enforced by ZAP on workers |
| `ZMQ_CERTS_DIR` | `./certs` | Directory for `.key` / `.key_secret` and `authorized_clients/` certificates |
