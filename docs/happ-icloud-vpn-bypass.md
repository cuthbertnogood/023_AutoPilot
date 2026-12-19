# Happ VPN: обход для iCloud и Yandex Disk (с включённым VPN)

Заливка `bird`/`cloudd` и клиент **Yandex.Disk** идут **системным** стеком, не через SOCKS Happ. Надёжный обход — **ядренные маршруты** через Wi‑Fi (`en0`): Apple/`17.0.0.0/8` и хосты iCloud, сети Яндекса и /32 на `disk.yandex.*` / API, плюс merge `geosite:APPLE` в plist (`~/bin/happ-merge-ru-route.py`).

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
# icloud: gateway.icloud.com via en0 …; yandex: disk.yandex.ru via en0 …
```

## Ручной сброс

```bash
python3 scripts/happ_icloud_direct_route.py --apply --apply-os-routes --reload-tunnel
```

См. также [icloud-offload-repair-runbook.md](icloud-offload-repair-runbook.md).