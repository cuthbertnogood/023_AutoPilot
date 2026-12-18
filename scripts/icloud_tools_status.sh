#!/usr/bin/env bash
# Recursive icloud status for BACKUP_V2 (optional first positional path).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=icloud_tools_env.sh
source "$ROOT/scripts/icloud_tools_env.sh"
TARGET="$BACKUP_V2"
JSON=0
CLOUD_ONLY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --json) JSON=1 ;;
    --cloud) CLOUD_ONLY=1 ;;
    -*) echo "unknown flag: $1" >&2; exit 2 ;;
    *) TARGET="$1" ;;
  esac
  shift
done
ARGS=(status -r)
[[ "$JSON" -eq 1 ]] && ARGS+=(--json)
[[ "$CLOUD_ONLY" -eq 1 ]] && ARGS+=(--cloud)
exec "$ICLOUD_BIN" "${ARGS[@]}" "$TARGET"