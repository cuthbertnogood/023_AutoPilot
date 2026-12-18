#!/bin/zsh
# Install LaunchAgent to keep Apple/iCloud on direct while Happ is connected.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$REPO/scripts/launchd/su.ffg.happ.icloud-direct-route.plist"
DEST="$HOME/Library/LaunchAgents/su.ffg.happ.icloud-direct-route.plist"
UID_NUM=$(id -u)

sed -e "s|REPO_ROOT|$REPO|g" -e "s|HOME|$HOME|g" "$TEMPLATE" >"$DEST"
launchctl bootout "gui/${UID_NUM}" "$DEST" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$DEST"
launchctl enable "gui/${UID_NUM}/su.ffg.happ.icloud-direct-route" 2>/dev/null || true
echo "Installed $DEST"
echo "Log: $HOME/Library/Logs/happ-icloud-direct-route.log"