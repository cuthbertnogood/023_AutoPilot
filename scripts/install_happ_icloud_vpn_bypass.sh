#!/bin/zsh
# One-time + refresh: passwordless OS routes, LaunchAgent at login, apply now.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${HAPP_ICLOUD_BYPASS_PYTHON:-/opt/homebrew/bin/python3}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

REAL_USER="${SUDO_USER:-${USER}}"
run_as_user() {
  if [[ $(id -u) -eq 0 && -n "${REAL_USER}" && "${REAL_USER}" != root ]]; then
  sudo -u "$REAL_USER" -H "$@"
  else
  "$@"
  fi
}

echo "== sudoers (NOPASSWD happ_icloud_os_bypass.sh) =="
if [[ $(id -u) -ne 0 ]]; then
  exec sudo "$0"
fi
"$REPO/scripts/install_happ_icloud_sudoers.sh"

echo "== LaunchAgent (RunAtLoad + KeepAlive) =="
run_as_user "$REPO/scripts/install_happ_icloud_direct_agent.sh"

echo "== apply merge + kernel routes =="
run_as_user "$PY" "$REPO/scripts/happ_icloud_direct_route.py" --apply --apply-os-routes

echo "== probe =="
run_as_user "$PY" "$REPO/scripts/happ_icloud_direct_route.py" --probe