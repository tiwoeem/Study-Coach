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

MYSQL_TARGET_HOST="${MYSQL_HOST:-127.0.0.1}"
MYSQL_TARGET_PORT="${MYSQL_PORT:-3306}"
if [ -f "$ROOT_DIR/.env" ]; then
  ENV_MYSQL_HOST="$(grep -E '^MYSQL_HOST=' "$ROOT_DIR/.env" | tail -n 1 | cut -d '=' -f 2- | tr -d '"' | tr -d "'" || true)"
  ENV_MYSQL_PORT="$(grep -E '^MYSQL_PORT=' "$ROOT_DIR/.env" | tail -n 1 | cut -d '=' -f 2- | tr -d '"' | tr -d "'" || true)"
  [ -n "$ENV_MYSQL_HOST" ] && MYSQL_TARGET_HOST="$ENV_MYSQL_HOST"
  [ -n "$ENV_MYSQL_PORT" ] && MYSQL_TARGET_PORT="$ENV_MYSQL_PORT"
fi

if ! "$PYTHON" -c "import socket; s=socket.create_connection(('${MYSQL_TARGET_HOST}', int('${MYSQL_TARGET_PORT}')), 1.5); s.close()" 2>/dev/null; then
  if { [ "$MYSQL_TARGET_HOST" = "127.0.0.1" ] || [ "$MYSQL_TARGET_HOST" = "localhost" ]; } && command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    echo "Starting MySQL container (docker compose up -d mysql)..."
    MYSQL_HOST_PORT="$MYSQL_TARGET_PORT" docker compose up -d mysql
  else
    echo "WARNING: MySQL is not reachable at ${MYSQL_TARGET_HOST}:${MYSQL_TARGET_PORT}. Ensure MySQL is running before gateway startup."
  fi
fi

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
