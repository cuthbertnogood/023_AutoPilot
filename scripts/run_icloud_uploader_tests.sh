#!/bin/bash
# Eval for scripts/uploader.py — ensures .venv + pytest, then runs the suite.
# Usage: ./scripts/run_icloud_uploader_tests.sh [pytest args...]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$ROOT/.venv"
PY="$VENV/bin/python"

if [[ ! -x "$PY" ]]; then
  python3 -m venv "$VENV"
fi
"$PY" -m pip install -q -r "$ROOT/requirements-dev.txt"
exec "$PY" -m pytest "$ROOT/tests/test_icloud_uploader.py" "$@"