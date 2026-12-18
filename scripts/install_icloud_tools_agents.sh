#!/usr/bin/env zsh
# Install LaunchAgents for icloud-tools ops (download + cloud-only status).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
UID_NUM=$(id -u)
LAUNCHD="$REPO/scripts/launchd"
DEST_DIR="$HOME/Library/LaunchAgents"
OUT_DIR="$REPO/Output/iCloudOffload"
mkdir -p "$OUT_DIR"

# shellcheck source=icloud_tools_env.sh
source "$REPO/scripts/icloud_tools_env.sh"
BACKUP_ESC="$BACKUP_V2"

install_plist() {
  local src_label="$1"
  local template="$LAUNCHD/${src_label}.plist"
  local dest="$DEST_DIR/${src_label}.plist"
  sed \
    -e "s|REPO_ROOT|$REPO|g" \
    -e "s|ICLOUD_BIN|$ICLOUD_BIN|g" \
    -e "s|BACKUP_V2_PATH|$BACKUP_ESC|g" \
    "$template" >"$dest"
  launchctl bootout "gui/${UID_NUM}" "$dest" 2>/dev/null || true
  launchctl bootstrap "gui/${UID_NUM}" "$dest"
  launchctl enable "gui/${UID_NUM}/${src_label}" 2>/dev/null || true
  echo "Installed $dest"
}

for label in \
  su.ffg.autopilot.icloud-backup-download \
  su.ffg.autopilot.icloud-backup-status; do
  install_plist "$label"
done

echo "icloud binary: $ICLOUD_BIN"
echo "BACKUP_V2: $BACKUP_V2"
echo "Logs under: $OUT_DIR"