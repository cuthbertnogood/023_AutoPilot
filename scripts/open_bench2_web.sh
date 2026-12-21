#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
python3 "$ROOT/scripts/bench2_web.py" --restart --open --port 8792
echo "http://127.0.0.1:8792/bench2.html"