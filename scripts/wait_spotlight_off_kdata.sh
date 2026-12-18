#!/bin/bash
# Однократно: Spotlight выключен на K-DATA и K-DATA-2, индекс с тома удалён, затем read-only.
# То же делает подготовка копирования (run_icloud_offload.py, mount_kingston_readonly.sh).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 -u "$ROOT/scripts/kingston_volumes.py" --remount
