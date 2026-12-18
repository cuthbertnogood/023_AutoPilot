#!/usr/bin/env bash
# Force-download (materialize) tree under BACKUP_V2 or given path.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=icloud_tools_env.sh
source "$ROOT/scripts/icloud_tools_env.sh"
TARGET="${1:-$BACKUP_V2}"
JOBS="${ICLOUD_DOWNLOAD_JOBS:-8}"
exec "$ICLOUD_BIN" download -r -j "$JOBS" -v "$TARGET"