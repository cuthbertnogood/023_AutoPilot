# Bench заливки в iCloud

Синтетические файлы (100 КБ → 100 МБ → +100 МБ … до max на Kingston) копируются в **iCloud Drive → BACKUP_V2 → ICLOUD_BENCH → BENCH** тем же пайплайном, что offload (`copy_and_verify`, `upload_worker`, `poll_upload_window` / evict).

## Каталоги

| Путь | Роль |
|------|------|
| `~/Library/Caches/023_AutoPilot/icloud/bench_fixtures/` | Исходники перед копированием |
| `Output/iCloudBench/` | `status.json`, `results.jsonl`, `bench.html`, лог веб-сервера |
| `Output/iCloudOffload/` | Общий `icloud_upload_worker` |

## Запуск

```bash
python3 scripts/icloud_bench_web.py --restart --open --port 8793
python3 scripts/icloud_upload_bench.py --open
# без Kingston:
python3 scripts/icloud_upload_bench.py --max-bytes $((200*1024*1024)) --limit-sizes 2
python3 scripts/icloud_upload_bench.py --dry-run --max-bytes $((3*1024**3))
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

Интерпретация предела: максимальный размер с `guaranteed_at_s`; сбои смотреть в `results.jsonl` и `summary.largest_failed_size` (бенч при ошибке идёт к следующему размеру).