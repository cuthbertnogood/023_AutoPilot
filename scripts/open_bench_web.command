#!/bin/bash
# Double-click in Finder, or: open scripts/open_bench_web.command
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
exec python3 "$ROOT/scripts/bench_web.py" --restart --open --port 8791
