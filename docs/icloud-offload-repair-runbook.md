# iCloud offload: наблюдение и починка

Дополнение к [icloud-offload-k-data-2.md](icloud-offload-k-data-2.md).

- Снимки: [icloud-offload-repair-observations.jsonl](icloud-offload-repair-observations.jsonl)
- Попытки починки (структура): [icloud-offload-repair-attempts.jsonl](icloud-offload-repair-attempts.jsonl)
- Аудит: `python3 scripts/icloud_offload_repair_audit.py`

## Что запущено

| Компонент | Как проверить |
|-----------|----------------|
| UI + копирование | `pgrep -fl run_icloud_offload` или `pgrep -fl icloud_offload` |
| Заливка / `brctl` | `pgrep -fl icloud_upload_worker` |
| Статус | `http://127.0.0.1:8792/` |
| API | `curl -s http://127.0.0.1:8792/api/status`, `/api/upload/status`, `/api/upload/failures` |
| Лог | `Output/iCloudOffload/icloud_offload.log` (хвост) |
| Состояние | `Output/iCloudOffload/status.json` |

Перезапуск: `python3 scripts/icloud_offload.py --restart --open`. Остановка: `python3 scripts/icloud_offload.py --stop`.

## Фазы и что они значат

**Карточка тома** в `status.json` (`volumes.K-DATA.mounted`) обновляется при каждом flush и может не совпадать с устаревшим текстом фазы. Если тома `mounted: true`, а в UI или `message` всё ещё «подключите SSD» — обновите страницу или смотрите `phase` после reconcile (`status_reconciled`, `phase_raw` в JSON); см. [ADR 0007](adr/0007-offload-status-reconcile.md).

| Фаза | Обычная причина | Что делать |
|------|-----------------|------------|
| `waiting_ssd` | Том отвалился во время чтения (`_await_volume`) | Подключить K-DATA / K-DATA-2; скрипт сам ждёт `path.is_dir() && ismount`, потом снова read-only |
| `reconnecting` | `brctl quota` / сеть | Проверить интернет и iCloud; пауза не нужна |
| `waiting_upload` | Копия на диске, bird заливает | Смотреть очередь и `upload.stalled` в API |
| `copying` | Идёт копирование с Kingston | Не отключать USB; при отвале → `waiting_ssd` |

Код ожидания тома: `icloud_offload_work.py` → `_await_volume` (лог «том … пропал во время копирования»).

## Зависшая заливка (bird)

**Признаки:** `upload.stalled: true`, `upload.busy: false`, `upload_sockets` = 0, очередь в BACKUP не уменьшается.

**Автоматика** (`tick_bird_stall`):

- Прогресс = уменьшение `queue_bytes` или ESTABLISHED TCP у `bird` / `cloudd` / `nsurlsessiond` (не полагаться на `isUploading`).
- После **180 с** простоя (`BIRD_STALL_SEC`) — мягкий `killall bird cloudd`; после **3** таких циклов подряд — `killall -9`.
- Кулдаун между рестартами **120 с**.
- После рестарта — `nudge_stuck_local_uploads` ( `utime` крупнейших локальных файлов в BACKUP).
- **Не убивать `fileproviderd`** — в коде явно: теряются item ID.

**Ручные эксперименты (из сессий отладки):** иногда краткий прогресс был при окне без VPN Happ + hard `restart_bird`; скрипты репозитория **VPN не отключают**. Статус: `python3 scripts/happ_vpn.py status`. При активном VPN default route часто `utun*`, сокетов заливки 0.

Проверка одного файла:

```bash
fileproviderctl evaluate "$PATH_TO_FILE"
# ищем: isUploading, isUploaded, Saving asset failed, isz=
```

## Крупные файлы (≥ 100 МБ)

Два пути в карантин:

1. **При копировании с SSD** — если назначение под `quarantine_local` (stage `quarantined` в `manifest.jsonl`).
2. **После залива в BACKUP** — `trim_large_backup_inflight` / heal могут убрать лишние ≥100 МБ в `~/Library/Caches/023_AutoPilot/icloud/quarantine_local/`, пишут в `upload_failed.jsonl` при необходимости.

В UI/API — `/api/upload/failures`. Заливать такие объёмы отдельно или менять политику в коде.

Управление: `Output/iCloudOffload/upload_control.json` — `hold_large_quarantine`, `restore_quarantine` (см. `restore_quarantine_locals_to_backup`).

Дожать iso/img из очереди в якоря Яндекса, не кормить bird: пауза воркера и `hold_large_quarantine`, затем `python3 scripts/icloud_yandex_mirror.py --local-queue --min-bytes $((100*1024*1024)) --include-guaranteed --key 'K-DATA-2:…/file.iso'` (без `--key` обход всего BACKUP в CloudDocs может идти минутами).

### Рассинхрон manifest ↔ карантин (повторное копирование с SSD)

**Симптом:** в логе снова `copy …/Outlook-0005.tibx` (2.7 ГБ), файл уже в `quarantine_local`, в журнале может быть даже `stage: guaranteed`; USB отваливается на этой копии → `waiting_ssd`.

**Причина (код):** в `_run_job` пропуск идёт, если в BACKUP есть файл нужного размера или он `dataless`; если после heal файл только в `quarantine_local`, ветки для `guaranteed` / карантина **нет** → `needs_copy=True` и чтение с Kingston снова (`icloud_offload_work.py`, цикл `todo` ~3810–3838).

**Проверка:**

```bash
python3 scripts/icloud_offload_repair_audit.py
# или --json для полного списка repull_risks
```

На снимке 2026-12-16: **5** файлов (~15 ГБ), все `guaranteed` + только карантин (Outlook-0005.tibx, iso/img/ost/exe в Share-Disk).

**Воспроизведение:** heal `quarantine_large_locals_from_backup` → удаление из BACKUP → том смонтирован → последние 6 файлов в плане копирования включают эти ключи.

**Обход (до фикса в коде):** в планировщике учитывать `quarantine_dest_for` при `guaranteed`/`copied`; вручную — не переподключать SSD, пока не пометите ключи `quarantined` и не согласуете с карантином, или удерживайте `hold_large_quarantine` и не давайте копировщику дойти до хвоста.

## Авто-починка (воркер заливки)

При старте `icloud_upload_worker.py` → `_initial_reclaim`:

- `demote_false_guaranteed` / `promote_settled_copied` — журнал: снять `guaranteed`, если снова есть локальные байты; поднять `copied`/`uploaded` → `guaranteed`, если dest уже upload-settled (dataless). То же раз в ~45 с в цикле воркера. Карта на дашборде для неконечных стадий смотрит `dataless` на dest, не только `stage` в manifest.
- `drop_sync_junk` — мусор из BACKUP;
- `dirty_stale_packages` — «подтолкнул пакеты iCloud»;
- `drop_large_backup_when_quarantined` — убрать дубликаты ≥100 МБ из BACKUP в `~/Library/Caches/023_AutoPilot/icloud/upload_shelf/` (или удалить только если полка уже держит тот же файл), если копия в `quarantine_local`;
- `quarantine_large_locals_from_backup` — вынести застрявшие крупные из CloudDocs.

При `upload.stalled` → `heal_locals_via_offload_batch` (мелочь <100 МБ через `CloudDocs/_offload_batch`).

Фон: `ensure_bird_stall_watch` → `tick_bird_stall` (см. выше).

## `brctl evict` раньше времени

Ошибка −2008 / «невозможно исключить» — вызывали evict до `isUploaded`. Скрипт ждёт File Provider; ранний evict **останавливает** заливку.

## Индекс симптомов

| Симптом | Вероятная причина | Первая проверка |
|--------|-------------------|-----------------|
| `waiting_ssd`, current_file на `/Volumes/...` | USB отвал | `test -d /Volumes/K-DATA-2` |
| `upload.stalled`, sockets=0, VPN `utun*` | bird без TCP (часто VPN) | `python3 scripts/icloud_offload_observe_snapshot.py` |
| Очередь ГБ при малом `queue_files` | несколько огромных локалей | `/api/upload/failures` |
| `copy` крупного файла после карантина | repull risk | `python3 scripts/icloud_offload_repair_audit.py` |
| Оранжевые квадраты крупных файлов, в iCloud уже давно | manifest `copied`, dest dataless | дождаться воркера или `promote_settled_copied` (см. авто-починку) |
| `отложен, мало места` в логе | < свободно − 15 ГБ | `disk_free_bytes` в API |
| 11 items в failures, quarantine | ожидаемо для ≥100 МБ | `upload_failed.jsonl` |

## Журнал наблюдений

Снимок в stdout или append в JSONL:

```bash
python3 scripts/icloud_offload_observe_snapshot.py
python3 scripts/icloud_offload_observe_snapshot.py --append
```

## Разбор лога (что уже пробовали)

```bash
rg 'bird завис|пропал во время|крупные файлы|карантин|подтолкнул очередь' \
  Output/iCloudOffload/icloud_offload.log | tail -n 40
```

| Наблюдение из лога (2025-12-15…) | Исход |
|----------------------------------|--------|
| Мягкий/жёсткий `bird завис` + `подтолкнул очередь: 8 крупных` каждые ~3 мин | Очередь **байт** иногда падает с десятков ГБ до ~33 МБ после карантина крупных; **сокеты** при VPN часто остаются 0 |
| `bird завис (58 файлов / 33.40 GB)` | Мало файлов, но гигабайты в очереди — упирается в несколько огромных локалей, не в счётчик файлов |
| `том K-DATA(-2) пропал во время копирования` | Нормальная фаза `waiting_ssd`; нужен физический USB |
| Ручные сессии: VPN Happ off → hard `restart_bird` → сокеты | Иногда краткий прогресс; при `Connected` + `utun*` сокеты снова 0 |
| `killall -9 fileproviderd` (вне кода) | **Не повторять** — в коде только bird/cloudd |

## Быстрый чеклист (одной командой)

```bash
cd /Users/cuthbert/work/cursor/023_AutoPilot
for v in K-DATA K-DATA-2; do test -d "/Volumes/$v" && echo "$v OK" || echo "$v MISSING"; done
curl -s http://127.0.0.1:8792/api/status | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('phase'), d.get('message'))"
curl -s http://127.0.0.1:8792/api/upload/status | python3 -c "import sys,json; d=json.load(sys.stdin); u=d.get('upload',{}); print('stalled',u.get('stalled'),'idle_s',u.get('idle_s'),'qf',u.get('queue_files'))"
```

## Чего не делать

- `killall -9 fileproviderd` (ломает провайдер).
- Массовый `brctl evict` по всей очереди без `isUploaded`.
- Удалять файлы на Kingston до проверки на icloud.com и `dataless` в BACKUP.

## Процедура наблюдения (каждая проверка)

1. `python3 scripts/icloud_offload_observe_snapshot.py` — сравнить `phase`, `ssd`, `upload_sockets`, прогресс копирования.
2. Если что-то изменилось — `python3 scripts/icloud_offload_observe_snapshot.py --append` и при необходимости строка в [icloud-offload-repair-attempts.jsonl](icloud-offload-repair-attempts.jsonl).
3. Перед подключением SSD — `python3 scripts/icloud_offload_repair_audit.py` (repull risks).
4. После инцидента — `rg` по логу (см. выше) и привязка к `id` в attempts.

## Рекомендуемые правки кода (по наблюдению, не внедрены)

| Проблема | Где | Предложение |
|----------|-----|-------------|
| Repull с SSD при карантине | `_run_job`, цикл `todo` | Если `quarantine_dest_for(entry)` существует с тем же `size` — не ставить `needs_copy=True`; для `guaranteed` без файла в BACKUP проверять карантин |
| Manifest после heal | `quarantine_large_locals_from_backup` | Дописать в `manifest.jsonl` `stage: quarantined` (или снять `guaranteed`) |
| Заливка 0 sockets + VPN | ops / док | `sudo ./scripts/install_happ_icloud_vpn_bypass.sh` (см. [happ-icloud-vpn-bypass.md](happ-icloud-vpn-bypass.md)); ручной сброс: `--apply --apply-os-routes --reload-tunnel` |
| Хвост плана 6 файлов | прогресс 44367/44373 | После фикса repull — можно завершить копирование без повторных ~15 ГБ |

## Базовая линия (последнее подтверждение 2026-12-16 ~01:30)

| Параметр | Значение |
|----------|----------|
| Фаза | `waiting_ssd` (K-DATA-2 отвалился на `Outlook-0005.tibx`) |
| Тома | оба отсутствуют |
| Копирование | 44367 / 44373 файлов |
| Заливка | `stalled`, 0 TCP, VPN Happ / `utun6` |
| Repull risks | 5 файлов, ~15.6 ГБ, `guaranteed` + только карантин |
| Failures API | 11 (карантин + FAILED log) |

Дельта в логе с 01:25:57 **не было** (процесс ждёт SSD).

## Соответствие цели «наблюдение + как чинить»

| Что требовалось | Где зафиксировано |
|-----------------|-------------------|
| Симптомы | § Индекс симптомов, § Фазы |
| Причины | § bird, § repull/manifest, VPN в таблице лога |
| Воспроизведение | § Рассинхрон manifest ↔ карантин; `repair-attempts.jsonl` → `ssd-outlook-copy` |
| Попытки исправления | [icloud-offload-repair-attempts.jsonl](icloud-offload-repair-attempts.jsonl) |
| Рекомендации | § Чего не делать, § Рекомендуемые правки, § Процедура наблюдения |
| Наблюдение (снимки) | [icloud-offload-repair-observations.jsonl](icloud-offload-repair-observations.jsonl), `observe_snapshot.py`, § Базовая линия |
| Диагностика | `repair_audit.py` (repull risks) |