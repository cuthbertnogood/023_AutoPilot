#!/usr/bin/env bash
# Pin BACKUP_V2 (Keep Downloaded) via icloud-tools.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=icloud_tools_env.sh
source "$ROOT/scripts/icloud_tools_env.sh"
TARGET="${1:-$BACKUP_V2}"
exec "$ICLOUD_BIN" pin -r -v "$TARGET"