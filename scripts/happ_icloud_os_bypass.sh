#!/bin/zsh
# Kernel routes for iCloud / Apple / Yandex Disk (bypass Happ utun). Requires root.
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
  disk.yandex.ru
  disk.yandex.com
  cloud-api.disk.yandex.net
  down.disk.yandex.ru
  uploader.disk.yandex.ru
  downloader.disk.yandex.ru
  sync-disk.yandex.ru
  api.disk.yandex.net
  redirector.yandex.net
  passport.yandex.ru
  oauth.yandex.ru
)

# Classic Apple egress (often already via en0 on Happ).
route -n add -net 17.0.0.0 -netmask 255.0.0.0 "$GW" 2>/dev/null || true

# Yandex Disk CDN / API (subset of geoip:yandex — enough for sync while VPN is on).
yandex_nets=(
  37.140.0.0/16
  77.88.0.0/16
  87.250.224.0/19
  93.158.134.0/24
  141.8.128.0/17
  178.154.128.0/17
  213.180.192.0/19
)
for cidr in "${yandex_nets[@]}"; do
  ip=${cidr%/*}
  mask_bits=${cidr#*/}
  case $mask_bits in
    16) mask=255.255.0.0 ;;
    17) mask=255.255.128.0 ;;
    19) mask=255.255.224.0 ;;
    24) mask=255.255.255.0 ;;
    *) continue ;;
  esac
  route -n add -net "$ip" -netmask "$mask" "$GW" 2>/dev/null || true
done

stamp="/var/run/happ-icloud-os-bypass.stamp"
now=$(date +%s)
if [[ -f $stamp ]] && (( now - $(<"$stamp") < 300 )); then
  exit 0
fi

resolve_a() {
  local h=$1
  dig +time=2 +tries=1 +short "$h" A 2>/dev/null
}

for h in "${hosts[@]}"; do
  resolve_a "$h" | sort -u | while read -r ip; do
    [[ "$ip" =~ ^[0-9.]+$ ]] || continue
    route -n add -host "$ip" "$GW" 2>/dev/null || route -n change -host "$ip" "$GW" 2>/dev/null || true
  done
done

echo "$now" >"$stamp"