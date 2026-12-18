#!/bin/zsh
# Kernel routes for iCloud / Apple (bypass Happ utun). Requires root.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  exec sudo -n "$0" "$@" 2>/dev/null || exec sudo "$0" "$@"
fi

GW=$(networksetup -getinfo Wi-Fi 2>/dev/null | awk -F': ' '/^Router:/{print $2; exit}')
if [[ -z ${GW:-} ]]; then
  GW=$(ipconfig getoption en0 router 2>/dev/null)
fi
GW=${GW:?no en0 gateway (Wi‑Fi router)}

hosts=(
  gateway.icloud.com
  www.icloud.com
  cvws.icloud-content.com
  metrics.icloud.com
  p50-content.icloud.com
  setup.icloud.com
)

# Classic Apple egress (often already via en0 on Happ).
route -n add -net 17.0.0.0 -netmask 255.0.0.0 "$GW" 2>/dev/null || true

stamp="/var/run/happ-icloud-os-bypass.stamp"
now=$(date +%s)
if [[ -f $stamp ]] && (( now - $(<"$stamp") < 300 )); then
  exit 0
fi

resolve_a() {
  local h=$1
  host -t A "$h" 2>/dev/null | awk '/has address/{print $4}'
  dig +short "$h" A 2>/dev/null
}

for h in "${hosts[@]}"; do
  resolve_a "$h" | sort -u | while read -r ip; do
    [[ "$ip" =~ ^[0-9.]+$ ]] || continue
    route -n add -host "$ip" "$GW" 2>/dev/null || route -n change -host "$ip" "$GW" 2>/dev/null || true
  done
done

echo "$now" >"$stamp"