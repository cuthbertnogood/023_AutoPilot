#!/bin/bash
# Start bench dashboard in background and open the browser.
# Usage: ./scripts/open_bench_web.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
python3 "$ROOT/scripts/bench_web.py" --restart --open --port 8791
echo "http://127.0.0.1:8791/bench.html"
