# Happ VPN: обход для iCloud (заливка с включённым VPN)

Заливка `bird`/`cloudd` идёт **системным** сетевым стеком. Надёжный обход — **ядренные маршруты** Apple/`17.0.0.0/8` и /32 на хосты iCloud через шлюз Wi‑Fi (`en0`), плюс merge `geosite:APPLE` в plist Happ (`~/bin/happ-merge-ru-route.py`).

Скрипты offload **не отключают** Happ.

## Установка (один раз на Mac)

```bash
sudo ./scripts/install_happ_icloud_vpn_bypass.sh
```

Делает:

1. `/etc/sudoers.d/happ-icloud-os-bypass` — `happ_icloud_os_bypass.sh` без пароля (для LaunchAgent).
2. `~/Library/LaunchAgents/su.ffg.happ.icloud-direct-route.plist` — при входе в систему: сразу OS-маршруты (с повторами, пока не поднимется Wi‑Fi), каждые 12 с — merge + маршруты.
3. Разовый `--apply --apply-os-routes`.

Лог: `~/Library/Logs/happ-icloud-direct-route.log`.

## Проверка

```bash
python3 scripts/happ_icloud_direct_route.py --probe
# gateway.icloud.com via en0 (kernel bypass)
```

## Ручной сброс

```bash
python3 scripts/happ_icloud_direct_route.py --apply --apply-os-routes --reload-tunnel
```

См. также [icloud-offload-repair-runbook.md](icloud-offload-repair-runbook.md).