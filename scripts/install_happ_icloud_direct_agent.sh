#!/bin/zsh
# LaunchAgent only. Full boot setup: install_happ_icloud_vpn_bypass.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$REPO/scripts/launchd/su.ffg.happ.icloud-direct-route.plist"
DEST="$HOME/Library/LaunchAgents/su.ffg.happ.icloud-direct-route.plist"
UID_NUM=$(id -u)

sed -e "s|REPO_ROOT|$REPO|g" -e "s|HOME|$HOME|g" "$TEMPLATE" >"$DEST"
LABEL="su.ffg.happ.icloud-direct-route"
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || \
  launchctl bootout "gui/${UID_NUM}" "$DEST" 2>/dev/null || true
if ! launchctl bootstrap "gui/${UID_NUM}" "$DEST" 2>/dev/null; then
  if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
    echo "LaunchAgent already loaded (${LABEL})"
  else
    echo "bootstrap failed for ${LABEL}" >&2
    exit 1
  fi
fi
launchctl enable "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
echo "Installed $DEST"
echo "Log: $HOME/Library/Logs/happ-icloud-direct-route.log"