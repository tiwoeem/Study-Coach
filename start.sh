#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ -x "$ROOT_DIR/venv/bin/python" ]; then
  PYTHON="$ROOT_DIR/venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

LLM_MODE="${LLM_PROVIDER:-cloud}"
if [ ! -f "$ROOT_DIR/.env" ] && [ -z "${GROQ_API_KEY:-}" ] && [ "$LLM_MODE" != "local" ] && [ "$LLM_MODE" != "ollama" ]; then
  echo "WARNING: No .env file found and GROQ_API_KEY is not exported."
  echo "Copy .env.example to .env and add your GROQ_API_KEY (or set LLM_PROVIDER=local) before starting a live session."
fi

if [ ! -f "$ROOT_DIR/frontend/dist/index.html" ]; then
  echo "Building frontend..."
  npm --prefix "$ROOT_DIR/frontend" run build
fi

mkdir -p "$ROOT_DIR/logs"

cleanup() {
  echo ""
  echo "Stopping background workers..."
  [[ -n "${STT_PID:-}" ]] && kill "$STT_PID" 2>/dev/null || true
  [[ -n "${TTS_PID:-}" ]] && kill "$TTS_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

TTS_PROCESSES="${TTS_PROCESSES:-2}"

echo "Starting Local STT Worker (Faster-Whisper, ZeroMQ :5555)..."
"$PYTHON" "$ROOT_DIR/backend/stt_worker.py" --workers 4 --precision int8 > "$ROOT_DIR/logs/stt.log" 2>&1 &
STT_PID=$!

echo "Starting Local TTS Worker (Kokoro-82M INT8 ONNX x${TTS_PROCESSES} processes, ZeroMQ :5556)..."
"$PYTHON" "$ROOT_DIR/backend/tts_worker.py" --processes "$TTS_PROCESSES" > "$ROOT_DIR/logs/tts.log" 2>&1 &
TTS_PID=$!

echo ""
echo "=================================================="
echo "  Study Coach Workbench:  http://localhost:8000"
echo "  Admin Telemetry UI:     http://localhost:8000/dashboard (admin)"
echo "  Health Check:           http://localhost:8000/api/health"
echo "  Raw Metrics:            http://localhost:8000/metrics/ (admin)"
echo "  Worker Logs:            logs/stt.log, logs/tts.log"
echo "=================================================="
echo ""

"$PYTHON" -m uvicorn backend.gateway_service:app --host 0.0.0.0 --port 8000
