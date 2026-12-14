# AetherVoice — Local Neural Voice AI Workbench

[![CI — Build, Boot & Test](https://github.com/tiwoeeeem/study-coach/actions/workflows/ci.yml/badge.svg)](https://github.com/tiwoeeeem/study-coach/actions/workflows/ci.yml)

An ultra-low-latency, concurrent **Speech-to-Speech AI Study & Placement Interview Coach** built on a decoupled **Many-to-Few (M:N) local inference microservices architecture**, **Least-Inflight ZeroMQ `DEALER`/`ROUTER` multiplexing over Curve25519 + ZAP**, **Redis / SQLite WAL multi-replica coordination**, **15-minute JWT + rotating refresh security**, **15-tap FIR anti-aliasing `AudioWorklet` capture**, and split **queue vs inference Prometheus telemetry**.

---

## Key Architectural Highlights

- **100% Local STT + Multi-Process Local Neural TTS**:
  - **STT Worker ([backend/stt_worker.py](backend/stt_worker.py))**: Runs `faster-whisper` (`INT8` CTranslate2) locally with a lock-guarded bounded LRU `OrderedDict` cache (`--max-cached-models 2`), bounded admission shedding (`BUSY`), deadline expiry, and explicit `CANCEL` zombie-work suppression.
  - **TTS Worker ([backend/tts_worker.py](backend/tts_worker.py))**: Runs **Kokoro-82M (`kokoro-onnx`, INT8 quantized)** locally using `ProcessPoolExecutor` (`spawn` context via `--processes`) so each OS worker process owns an isolated `libespeak-ng` C state and Kokoro ONNX session at native **24,000 Hz PCM** output.
- **Bounded Gateway Backpressure & `1,280 B` Shared ONNX VAD ([backend/vad_engine.py](backend/vad_engine.py), [backend/gateway_service.py](backend/gateway_service.py))**:
  - One shared stateless `onnxruntime.InferenceSession` in the Gateway (zero PyTorch dependency) + `1,280 B` NumPy state + 128ms pre-roll per connection + `448 ms` VAD endpointing.
  - Enforces a `16 KB` incoming WebSocket binary frame cap (`1009`), bounded `audio_in_queue` / `turn_queue` / `ws_out_queue` queues, and a `10 s` slow-consumer send timeout.
- **Least-Inflight CurveZMQ Routing, Deadlines & `CANCEL` ([backend/zmq_client.py](backend/zmq_client.py))**:
  - Multi-endpoint `DEALER` pool probes workers via `PING`/`PONG` every 5s, routes requests by weighted inflight depth, tags every RPC with `trace_id` and `deadline_ms`, and sends `CANCEL <req_id>` immediately on client barge-in so stale jobs never burn worker CPU.
- **Zero-Trust AuthN, Refresh Rotation, Multi-Replica Coordination & Conversations ([backend/auth.py](backend/auth.py))**:
  - Non-blocking `asyncio.to_thread` `scrypt` + bounded semaphore + per-IP login rate limits (`429`).
  - Single startup admin account bootstrap (`ADMIN_BOOTSTRAP_EMAIL` / `ADMIN_BOOTSTRAP_PASSWORD`, defaulting to `admin@studycoach.local`).
  - `15 min` HS256 access JWTs + rotating `7 d` `HttpOnly; SameSite=Strict` refresh tokens with reuse-replay family revocation + double-submit `X-CSRF-Token` + single-use 30s WS tickets (`POST /api/auth/ws-ticket`) + CSWSH `Origin == Host` verification.
  - Pluggable `RedisCoordinationBackend` (`REDIS_URL`) or atomic SQLite WAL fallback (`DELETE ... RETURNING` + TTL session leases) across Gateway replicas.
  - Resumable SQLite conversations (`/api/conversations`) with pinned-topic rolling summary compaction.
- **DSP & Adaptive Playout Frontend ([frontend/](frontend/))**:
  - Off-main-thread `AudioWorklet` ([pcm-capture-worklet.js](frontend/public/pcm-capture-worklet.js)) runs a **15-tap Hamming-windowed Sinc low-pass FIR filter ($f_c = 7.4\text{ kHz}$)** before downsampling, supports optional **ITU-T G.711 `mulaw8`** 2× wire compression ([backend/audio_codec.py](backend/audio_codec.py)), abbreviation-safe `ClauseChunker` ([backend/text_chunker.py](backend/text_chunker.py)), and an **RFC 3550 EWMA adaptive playout jitter buffer (`15–80 ms`)** with 3ms cosine anti-click ramps.

---

## Quick Start

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Pre-download local Kokoro-82M INT8 ONNX weights (~115 MB total)
./venv/bin/python -m backend.tts_worker --download-only

# Build React workbench
npm --prefix frontend install
npm --prefix frontend run build

# Configure environment & run full local stack
cp .env.example .env
# Edit .env with GROQ_API_KEY (or "dummy" for mock LLM testing)
./start.sh
```

Or run services individually:
```bash
./venv/bin/python backend/stt_worker.py --workers 4 --precision int8
./venv/bin/python backend/tts_worker.py --processes 2
./venv/bin/uvicorn backend.gateway_service:app --host 0.0.0.0 --port 8000
```

### Verification Suite

```bash
./venv/bin/python scripts/test_stt.py
./venv/bin/python scripts/measure_metrics.py scripts/test_payload.pcm
./venv/bin/python scripts/load_test.py
```
