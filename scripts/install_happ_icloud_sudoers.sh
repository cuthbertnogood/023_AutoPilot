#!/bin/zsh
# One-time: allow OS bypass script without password (for launchd / offload).
set -euo pipefail
SCRIPT="$(cd "$(dirname "$0")" && pwd)/happ_icloud_os_bypass.sh"
USER_NAME="${SUDO_USER:-$(logname 2>/dev/null || whoami)}"
DEST="/etc/sudoers.d/happ-icloud-os-bypass"
LINE="$USER_NAME ALL=(root) NOPASSWD: $SCRIPT"
if [[ $(id -u) -ne 0 ]]; then
  exec sudo "$0"
fi
printf '%s\n' "$LINE" >"$DEST"
chmod 440 "$DEST"
visudo -c -f "$DEST"
echo "OK: $DEST"