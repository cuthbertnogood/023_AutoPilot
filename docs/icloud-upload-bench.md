# Bench заливки в iCloud

Синтетические файлы (100 КБ → 100 МБ → +100 МБ … до выбранного max) **создаются в кэше**, оттуда копируются в **iCloud Drive → BACKUP_V2 → ICLOUD_BENCH → BENCH**. Kingston и `inventory.jsonl` по умолчанию **не** используются. Пайплайн заливки: `copy_and_verify`, `upload_worker`, `poll_upload_window` / evict.

## Каталоги

| Путь | Роль |
|------|------|
| `~/Library/Caches/023_AutoPilot/icloud/bench_fixtures/` | Генерация и чтение фикстур (`bench_<bytes>.bin`) |
| `Output/iCloudBench/` | `status.json`, `results.jsonl`, `bench.html`, лог веб-сервера |
| `Output/iCloudOffload/` | Общий `icloud_upload_worker` |

## Запуск

```bash
python3 scripts/icloud_bench_web.py --restart --open --port 8793
python3 scripts/icloud_upload_bench.py --open
# max лестницы: --max-bytes, env ICLOUD_BENCH_MAX_BYTES, иначе 3 GiB (не от размера уже лежащих фикстур)
python3 scripts/icloud_upload_bench.py --prepare-fixtures
python3 scripts/icloud_upload_bench.py --max-bytes $((200*1024*1024)) --limit-sizes 2
python3 scripts/icloud_upload_bench.py --dry-run
# как раньше, max с SSD-карты offload:
# python3 scripts/icloud_upload_bench.py --max-from-inventory --open
```

Дашборд: [http://127.0.0.1:8793/bench.html](http://127.0.0.1:8793/bench.html). Очередь bird (крупные файлы): `GET /api/upload/status`.

## Timeline (метрики стадий)

Якорь **`t0`** — `time.monotonic()` сразу перед `copy_and_verify`. Все поля `*_at_s` и `durations.*` в `status.json` → `files[].timeline` — **секунды от t0**, не wall-clock.

| Поле | Смысл |
|------|--------|
| `prep_s` | Генерация фикстуры до t0 (информация, не в сумме стадий) |
| `copy_end_s` | Конец копирования в BACKUP |
| `cloud_at_s` | Первый `isUploaded=1` (файл в облаке) |
| `guaranteed_at_s` | `upload_settled` + dataless (локаль снята) |
| `durations.copy_s` | Длительность копирования (= `copy_end_s`) |
| `durations.upload_s` | `cloud_at_s - copy_end_s` |
| `durations.after_cloud_s` | `guaranteed_at_s - cloud_at_s` |
| `durations.total_s` | До `guaranteed_at_s` (или текущее t при сбое) |
| `live.now_since_copy_s` | Текущее t от копирования (в работе) |
| `live.current_segment` | `copy` \| `upload` \| `after_cloud` \| `done` |

По умолчанию успех файла — **заливка в облако** (`isUploaded=1`), без ожидания `brctl evict` (на `ICLOUD_BENCH` часто «невозможно исключить»). Строго как offload: `--wait-evict`. Предел лестницы: максимальный размер с `guaranteed_at_s`; сбои — `results.jsonl`, `summary.largest_failed_size`.