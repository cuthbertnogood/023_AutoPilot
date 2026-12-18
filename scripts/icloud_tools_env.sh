# shellcheck shell=bash
# Source from icloud_tools_*.sh — do not execute alone.
ICLOUD_ROOT="${ICLOUD_ROOT:-$HOME/Library/Mobile Documents/com~apple~CloudDocs}"
BACKUP_V2="${BACKUP_V2:-$ICLOUD_ROOT/BACKUP_V2}"
if [[ -z "${ICLOUD_BIN:-}" ]]; then
  ICLOUD_BIN="$(command -v icloud || true)"
fi
if [[ -z "$ICLOUD_BIN" || ! -x "$ICLOUD_BIN" ]]; then
  echo "icloud-tools not found; run: brew tap icanhasjonas/tap && brew trust icanhasjonas/tap/icloud-tools && brew install icloud-tools # unlink icloudpd if name clash" >&2
  exit 127
fi