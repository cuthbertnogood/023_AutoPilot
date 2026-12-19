---
name: iCloud Yandex anchors
overview: "Довести выгрузку Kingston до «хотя бы одного облака»: iCloud — основной путь до guaranteed; после первого подтверждённого сбоя файла — якорь в локальной папке Яндекса, без повторной подачи в bird. Затем возобновить живой прогон."
todos:
  - id: glossary-adr
    content: "CONTEXT.md: зеркало сбоев, локальная папка Яндекса, облачный якорь, подтверждённый сбой; ADR 0006"
    status: completed
  - id: anchor-mirror
    content: Якорь по размеру в Яндексе без обязательного source; снять BACKUP/полку/карантин; вычеркнуть из очереди сбоев
    status: completed
  - id: skip-retry
    content: Copy и restore карантина не кормят bird якорями и уже сорвавшимися ключами; не зеркалить очередь в reconnecting
    status: completed
  - id: tests
    content: "tests/test_yandex_mirror.py: dest-without-source, drop extras, skip restore/copy, link-down"
    status: completed
  - id: docs
    content: "icloud-offload-k-data-2.md + docstring воркера: оранжевый = готово, BACKUP_V2, политика якоря"
    status: completed
  - id: resume-offload
    content: "После кода: Happ не трогать; restart страницы и воркера; backlog с Kingston для 8 no_source"
    status: completed
isProject: false
---

# Выгрузка: iCloud основной, Яндекс — якорь сбоя

Гриль зафиксировал контракт. Код сейчас ему противоречит: Яндекс копирует сбои, но карантин снова кормит bird, копирование с SSD не считает якорь «готово», `mirror_failed_upload_to_yandex` требует источник даже если файл уже лежит в Яндексе.

## Контракт (ubiquitous language)

После подтверждения плана записать в [`CONTEXT.md`](CONTEXT.md) (без деталей реализации):

- **Зеркало сбоев** — копия в Yandex Disk `BACKUP/k-data`, сделанная потому что заливка в iCloud не подтверждена. _Avoid_: второе облако, полное зеркало.
- **Локальная папка Яндекса** — `~/Yandex.Disk.localized/BACKUP/k-data/…` на Mac; клиент Disk ещё может не долить в облако. _Avoid_: облако Яндекса.
- **Облачный якорь** — файл сохранён для выгрузки: либо guaranteed в iCloud (`dataless` после сверки), либо размер совпал в локальной папке Яндекса. _Avoid_: заливка завершена, синхронизация.
- **Подтверждённый сбой заливки** — сбой конкретного файла при живой связи (isz=0 / таймаут этого файла / не подтвердили перед evict). _Avoid_: нет связи с iCloud.

ADR (hard to reverse + surprising + trade-off) — [`docs/adr/0006-yandex-failure-mirror-anchor.md`](docs/adr/0006-yandex-failure-mirror-anchor.md): не дублируем успешный iCloud в Яндекс; якорь локальный, воркер не ждёт клиент Disk; нет связи ≠ сбой файла.

Оранжевый квадрат на карте = якорь = **готово**, не «ещё дожмём iCloud».

```mermaid
flowchart TD
  kingston[Kingston]
  backup[BACKUP_V2]
  icloud[iCloud guaranteed]
  fail[Confirmed per-file failure]
  yandex[Local Yandex folder]
  drop[Drop BACKUP shelf quarantine]
  waitLink[reconnecting wait]

  kingston --> backup
  backup --> icloud
  backup --> fail
  fail --> yandex
  yandex --> drop
  backup --> waitLink
  waitLink --> backup
```

## Правило

1. Новый файл: Kingston → `BACKUP_V2` → iCloud до guaranteed.
2. Первый **подтверждённый сбой этого файла** (не `reconnecting`) → полка → копия в [`YANDEX_KDATA_ROOT`](scripts/icloud_offload_work.py) → якорь.
3. После совпадения размера в Яндексе: убрать файл из BACKUP_V2, `upload_shelf`, `quarantine_local`. Kingston не трогать.
4. Якорь и предыдущий сбой: **не** копировать снова в BACKUP, **не** `restore_quarantine_locals_to_backup`.
5. Нет связи (`brctl quota` / фаза `reconnecting`) — ждать iCloud, очередь в Яндекс не сбрасывать.
6. Клиент Яндекса дольёт сам; скрипт это не ждёт.

## Код

Центр: [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py), воркер [`scripts/icloud_upload_worker.py`](scripts/icloud_upload_worker.py).

- **`mirror_failed_upload_to_yandex`**: если dest уже нужного размера — `skipped_exists` и якорь **без** источника. Сейчас `no_source` на 8 крупных (vdi/iso/ost/…) при живом dest или при отключённом SSD.
- После `copied` / `skipped_exists`: функция «снять mac-копии вне Яндекса» (BACKUP / полка / карантин), обновить `storage_locations`.
- **`_run_job` skip** (~5256–5281): не копировать в BACKUP, если якорь уже есть **или** в `upload_failed` уже есть подтверждённый сбой этого ключа (не `g`). Иначе снова Outlook/iso с Kingston в CloudDocs.
- **`restore_quarantine_locals_to_backup`**: пропуск yandex-якорей и ключей с подтверждённым сбоем.
- **`build_upload_failures_payload`**: якорь вычёркивает файл из очереди «Не в iCloud».
- Страж: не вызывать зеркало пачкой во время `reconnecting`.
- Воркер: backlog на старте остаётся; после копирования — снятие лишних копий. Не возвращать якоря в BACKUP.

Тесты — новый [`tests/test_yandex_mirror.py`](tests/test_yandex_mirror.py): dest без source = якорь; после якоря dest нет в BACKUP/полке/карантине; restore карантина не трогает якорь; copy skip; link-down не зеркалит очередь.

Документация одним заходом в конце: [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md) (оранжевый = готово, BACKUP_V2, не «≥100 МБ не попадают в iCloud при копировании»), docstring воркера.

## Живой прогон (после кода, тот же Mac)

Состояние на 18 дек: скан 41288 / ~230 ГБ, копирование оборвалось (`waiting_ssd` / `files_done: 0` в status после рескана), воркер `reconnecting`, yandex backlog `failed=8` (`no_source`). Тома в последнем status снова смонтированы.

1. Happ **не** отключать; статус `python3 scripts/happ_vpn.py status`.
2. `python3 scripts/icloud_offload.py --restart --open` — копирование хвоста в iCloud, воркер заливки, backlog Яндекса с Kingston для уже сорвавшихся крупных.
3. Готово по скрипту: каждый ключ инвентаря либо `g`, либо якорь `y`. Облако Яндекса — на стороне клиента Disk.

Реализацию — **новый чат** (`/continue_plan` по todo): этот гриль уже тяжёлый.