#!/bin/bash
# Remount K-DATA and K-DATA-2 read-only (Kingston XS2000 data volumes).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 -u "$ROOT/scripts/kingston_volumes.py" --remount