#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ -x "$ROOT_DIR/venv/bin/python" ]; then
  PYTHON="$ROOT_DIR/venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

if [ ! -f "$ROOT_DIR/.env" ] && [ -z "${GROQ_API_KEY:-}" ]; then
  echo "WARNING: No .env file found and GROQ_API_KEY is not exported."
  echo "Copy .env.example to .env and add your GROQ_API_KEY before starting a live session."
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

echo "Starting STT Worker (port 5555)..."
"$PYTHON" "$ROOT_DIR/backend/stt_worker.py" --workers 4 --precision int8 > "$ROOT_DIR/logs/stt.log" 2>&1 &
STT_PID=$!

echo "Starting TTS Worker (port 5556)..."
"$PYTHON" "$ROOT_DIR/backend/tts_worker.py" > "$ROOT_DIR/logs/tts.log" 2>&1 &
TTS_PID=$!

echo ""
echo "=================================================="
echo "  Study Coach UI:         http://localhost:8000"
echo "  Prometheus Dashboard:   http://localhost:8000/dashboard"
echo "  Health Check:           http://localhost:8000/api/health"
echo "  Raw Metrics:            http://localhost:8000/metrics/"
echo "  Worker Logs:            logs/stt.log, logs/tts.log"
echo "=================================================="
echo ""

"$PYTHON" -m uvicorn backend.gateway_service:app --host 0.0.0.0 --port 8000
