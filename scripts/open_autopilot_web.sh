#!/bin/bash
# AutoPilot dashboard. Prefer LaunchAgent (survives agent shell / exit 137).
# Usage: ./scripts/open_autopilot_web.sh [--supervise]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="${ROOT}/.venv/bin/python"
OUT="${ROOT}/Output/AutoPilot"
PORT="${AUTOPILOT_WEB_PORT:-8794}"
LOG="${OUT}/autopilot_web.log"
mkdir -p "$OUT"

port_up() {
  lsof -nP -iTCP:"${PORT}" -sTCP:LISTEN -t >/dev/null 2>&1
}

if [[ "${1:-}" == "--supervise" ]]; then
  while true; do
    if port_up; then
      sleep 10
    else
      exec "$PY" "$ROOT/scripts/autopilot/web.py" --port "${PORT}"
    fi
  done
fi

if ! port_up; then
  nohup "$PY" "$ROOT/scripts/autopilot/web.py" --port "${PORT}" >>"$LOG" 2>&1 &
  disown
  for _ in $(seq 1 40); do
    curl -sf -o /dev/null "http://127.0.0.1:${PORT}/autopilot.html" && break
    sleep 0.1
  done
fi
TOKEN="$(cat "${OUT}/web_token.txt")"
URL="http://127.0.0.1:${PORT}/autopilot.html?token=${TOKEN}"
echo "$URL"
open "$URL" 2>/dev/null || true
