#!/bin/bash
# Start bench5 dashboard in background and open the browser.
# Usage: ./scripts/open_bench5_web.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
python3 "$ROOT/scripts/bench5_web.py" --restart --open --port 8796
echo "http://127.0.0.1:8796/bench5.html"
