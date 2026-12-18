---
name: iCloud upload bench
overview: Бенч синтетических файлов (100 КБ → 100 МБ → +100 МБ … до max на Kingston) с копированием в `BACKUP_V2/ICLOUD_BENCH/` тем же пайплайном, что offload, ожиданием заливки/evict, метриками на `time.monotonic()` и отдельным веб-дашбордом на :8793.
todos:
  - id: ladder-fixtures
    content: "icloud_upload_bench.py: лестница размеров, скан max Kingston, потоковая генерация bench_fixtures в кэше"
    status: in_progress
  - id: copy-wait
    content: Цикл copy_and_verify + ensure_upload_worker + drain_inflight/evict, monotonic timings, results.jsonl, continue-on-fail
    status: pending
  - id: bench-web
    content: icloud_bench_web.py + Output/iCloudBench/bench.html (poll status, стадии local/cloud)
    status: pending
  - id: docs-smoke
    content: Краткая doc + команды smoke/limit-sizes
    status: pending
isProject: false
---

# Bench заливки в iCloud

## Цель

- Построить лестницу размеров: **100 КБ**, **100 МБ**, далее **200, 300, … МБ** шагом **100 МБ** до **максимального размера обычного файла** на томах K-DATA / K-DATA-2 (или явный `--max-bytes`).
- Для каждого размера: сгенерировать файл (случайные байты потоково), скопировать в iCloud как в offload, дождаться «в облаке» и **гарантированно** (dataless / evict), замерить длительности через **`time.monotonic()`** (не системные часы).
- При сбое/таймауте на размере **N** — пометить failed и **идти дальше** (ваш выбор).
- UI: как [Output/Bench/bench.html](Output/Bench/bench.html) / offload — локальная копия vs облако после evict.

## Архитектура

```mermaid
flowchart TB
  gen[bench_fixtures в кэше]
  runner[icloud_upload_bench.py]
  work[icloud_offload_work.copy_and_verify drain poll evict]
  worker[icloud_upload_worker.py]
  icloud[BACKUP_V2/ICLOUD_BENCH]
  status[Output/iCloudBench/status.json]
  web[icloud_bench_web.py :8793]
  gen --> runner
  runner --> work
  work --> icloud
  runner -->|ensure_upload_worker| worker
  worker --> icloud
  runner --> status
  web --> status
```

| Путь | Назначение |
|------|------------|
| `~/Library/Caches/023_AutoPilot/icloud/bench_fixtures/` | Исходники `bench_100kb.bin`, `bench_100mb.bin`, … (генерация по требованию) |
| `…/Mobile Documents/.../BACKUP_V2/ICLOUD_BENCH/BENCH/…` | Цель в iCloud (volume-псевдоним `BENCH`, не K-DATA) |
| [Output/iCloudOffload](Output/iCloudOffload) | **Общий** `upload_worker` + карантин ≥100 МБ ([`scripts/icloud_upload_lifecycle.py`](scripts/icloud_upload_lifecycle.py)) |
| `Output/iCloudBench/` | `status.json`, `results.jsonl`, `bench.log`, `bench.html`, pid/log веб-сервера |

Переиспользуем из [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py):

- `FileEntry`, `copy_and_verify`, `partial_for`, `dest_for`, `upload_settled`, `is_dataless`, `has_local_bytes`, `icloud_item_upload_info`, `poll_upload_window` / `drain_inflight`, `_try_brctl_evict`, `icloud_link_snapshot`
- Скан max-размера: `scan_volumes(kingston_volumes.KINGSTON_VOLUMES)` → `max(e.size for e in summary.files)`; если тома не смонтированы — `--max-bytes` или кэш последнего скана (опционально `--max-from-manifest` из `Output/iCloudOffload/manifest.jsonl`).

**Важно:** лестница может занять **десятки ГБ** в кэше, если хранить все фикстуры. По умолчанию — генерировать перед копированием; после `guaranteed` удалять фикстур из кэша (флаг `--keep-fixtures`).

## Скрипт бенча — [`scripts/icloud_upload_bench.py`](scripts/icloud_upload_bench.py)

1. **План размеров** — функция `bench_size_ladder(max_bytes) -> list[int]`; если `max_bytes` не кратен сетке 100 МБ, добавить финальную точку `max_bytes`.
2. **`ensure_fixtures(dir, sizes)`** — `secrets.token_bytes` / `os.urandom` блоками ~8 МБ, имена с суффиксом размера, idempotent (пропуск если размер и SHA совпадают).
3. **Старт:** `ensure_upload_worker(Output/iCloudOffload)` ([`icloud_upload_lifecycle`](scripts/icloud_upload_lifecycle.py)); опционально `icloud_bench_web.ensure_server --open`.
4. **Цикл по размерам** (строго **по одному файлу** в очереди, чтобы не триггерить лишний карантин):
   - `entry = FileEntry(volume="BENCH", rel=f"upload_bench_{size}.bin", src=fixture, size=size)`
   - `dest = backup_root / "ICLOUD_BENCH" / "BENCH" / rel` (или `backup_root / "BENCH" / …` под подпапкой `ICLOUD_BENCH` — единый префикс в Finder)
   - Фазы с метками `t0=monotonic()`: `generating` → `copying` (`copy_and_verify`) → `waiting_upload` (`drain_inflight` на одном `pending={dest: entry}`) → `guaranteed` (`upload_settled` + dataless)
   - Параллельно опрашивать `icloud_item_upload_info` → поля `uploaded`, `uploading`, `isz` в статусе
   - Таймаут на размер: env/флаг `--per-file-timeout` (дефолт разумный, напр. 6–12 ч для крупных; не 7 суток как у offload)
   - При таймауте: `stage=failed`, запись в `results.jsonl`, **следующий размер**
5. **`write_status` атомарно** в `Output/iCloudBench/status.json` каждые ~1 с и на смене фазы.

Поля `status.json` (черновик):

- `phase`, `run_id`, `sizes_total`, `index`, `current_size`, `max_bytes_flash`
- `summary`: `last_guaranteed_size`, `largest_failed_size`, `elapsed_mono_s`
- `files[]`: `size`, `name`, `stage` (`pending|copying|local|uploading|uploaded|guaranteed|failed|timeout`), `local_bytes`, `logical_bytes`, `dataless`, `isz`, `timings` (`copy_s`, `wait_upload_s`, `to_guaranteed_s`, `total_s`), `error`

Сухой прогон: `--dry-run` (только лестница + диск).

## Веб — [`scripts/icloud_bench_web.py`](scripts/icloud_bench_web.py) + [`Output/iCloudBench/bench.html`](Output/iCloudBench/bench.html)

- Порт **8793** (8791 bench mp4, 8792 offload).
- Обёртка по образцу [`scripts/bench_web.py`](scripts/bench_web.py): `--restart`, `--open`, `--ensure`, pidfile, проверка curl.
- Страница: CSS из bench/offload (`--bg`, `--panel`, `--accent`); карточки (текущий файл, фаза, last guaranteed, failed count, elapsed mono); таблица всех размеров со стадиями; для активного — полоски «на диске в BACKUP» / «isz в облако» / dataless; poll `status.json` 1 с.
- Опционально GET `/api/upload/status` — проброс `read_upload_status_file` из offload (очередь bird для ≥100 МБ).

## Запуск (после реализации)

```bash
python3 scripts/icloud_bench_web.py --restart --open --port 8793
python3 scripts/icloud_upload_bench.py --open
# без Kingston: python3 scripts/icloud_upload_bench.py --max-bytes $((3*1024**3))
```

Одновременно с полной выгрузкой K-DATA лучше не гонять (общий worker и bird); бенч только пишет под `ICLOUD_BENCH/`.

## Документация (в конце задачи)

- Короткая секция в [docs/icloud-offload-k-data-2.md](docs/icloud-offload-k-data-2.md) или новый `docs/icloud-upload-bench.md`: назначение, пути, порты, интерпретация `last_guaranteed_size` vs `failed`.

## Проверка

1. Smoke: `--dry-run` и генерация только 100 КБ + 100 МБ (`--limit-sizes 2`).
2. Полный прогон с открытым дашбордом: видны переходы local → uploading → guaranteed; в Finder `ICLOUD_BENCH` растёт; после guaranteed локальные байты уходят (dataless).
3. Итог: `results.jsonl` + `summary.largest_failed_size` для анализа предела.