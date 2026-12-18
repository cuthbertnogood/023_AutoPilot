---
name: Bench dashboard stage timing
overview: "Доработать бенч и дашборд: для каждого файла фиксировать три фазы (копирование, заливка, в облаке, локаль снята) с длительностями и метками времени в секундах монотонных **от старта копирования** (t0 = начало `copy_and_verify`)."
todos:
  - id: timeline-json
    content: "icloud_upload_bench.py: timeline от t0 copy, cloud_at_s + guaranteed_at_s, live elapsed в status.json"
    status: completed
  - id: bench-html-stages
    content: "bench.html: таблица стадий + сегментная шкала; icloud_bench_web.py :8793"
    status: completed
  - id: doc-timeline
    content: docs/icloud-upload-bench.md — расшифровка timeline
    status: completed
isProject: false
---

# Метрики стадий на дашборде iCloud bench

## Контекст

Сейчас есть только [`scripts/icloud_upload_bench.py`](scripts/icloud_upload_bench.py): в `files[].timings` лежат `copy_s`, `wait_upload_s`, `to_guaranteed_s` (часть отсчётов — **от конца копирования**). Веб [`icloud_bench_web.py`](scripts/icloud_bench_web.py) и [`Output/iCloudBench/bench.html`](Output/iCloudBench/bench.html) из [плана](.cursor/plans/icloud_upload_bench_f11ecdd5.plan.md) ещё не добавлены — дашборд сразу делаем с новой схемой.

**Якорь:** `t0 = time.monotonic()` сразу перед `copy_and_verify`. Генерация фикстуры **вне** шкалы (отдельная плашка «подготовка» без включения в три стадии).

## Семантика стадий

| Стадия в UI | Начало | Конец (однократная фиксация) |
|-------------|--------|------------------------------|
| **Копирование** | `t0` | `copy_and_verify` успешно завершён |
| **Заливка в iCloud** | конец копирования | первый опрос: `isUploaded=1` (`icloud_item_upload_info`) |
| **В облаке** | момент `isUploaded` | метка `cloud_at_s` (не длительность — точка на шкале); длительность заливки = `cloud_at_s - copy_end_s` |
| **Локаль снята** | — | `upload_settled` + `dataless` (или успешный evict из `poll_upload_window`) → `guaranteed_at_s` |

На дашборде для каждого файла показываем **обе** конечные метки от `t0`: **«в облаке»** (`cloud_at_s`) и **«локаль снята»** (`guaranteed_at_s`), плюс длительности сегментов.

```mermaid
gantt
  title Шкала от t0 (секунды от copy_start; подписи = copy_end_s, cloud_at_s, guaranteed_at_s)
  dateFormat X
  axisFormat %s
  section File
  Копирование :copy, 0, 5
  Заливка в iCloud :upload, after copy, 12
  Локаль ещё на диске :local, after upload, 8
```

Пока файл в работе: для активной стадии писать `…_at_s: null` и **`elapsed_s`** = `monotonic() - t0` (и отдельно `stage_elapsed_s` внутри текущего сегмента).

## Изменения в [`scripts/icloud_upload_bench.py`](scripts/icloud_upload_bench.py)

1. Заменить/дополнить `timings` объектом **`timeline`** (все `*_s` — float, 2 знака, от `t0`):

```json
"timeline": {
  "anchor": "copy_start",
  "prep_s": null,
  "copy_end_s": null,
  "cloud_at_s": null,
  "guaranteed_at_s": null,
  "durations": {
    "copy_s": null,
    "upload_s": null,
    "after_cloud_s": null,
    "total_s": null
  },
  "live": {
    "now_since_copy_s": null,
    "current_segment": "copy|upload|waiting_cloud|after_cloud|done"
  }
}
```

- `prep_s`: `t_copy - t_file_start` (только инфо, не в суммарной «трёх стадиях»).
- После копирования: `copy_end_s`, `durations.copy_s = copy_end_s`.
- В `wait_guaranteed`: передать **`t0`** (не только `t_copy_end`); при первом `uploaded=True` зафиксировать `cloud_at_s`; при guaranteed — `guaranteed_at_s`.
- Производные: `upload_s = cloud_at_s - copy_end_s`, `after_cloud_s = guaranteed_at_s - cloud_at_s`, `total_s = guaranteed_at_s` (или `now - t0` если ещё не finished).
- В `on_tick` обновлять `live.now_since_copy_s` и `observe_file` (`isz`, `local_bytes`, `dataless`) для полосок прогресса.
- Во время **`copying`**: опционально `on_chunk` → `live.copy_progress_bytes` / `size` для полосы копирования.
- `results.jsonl`: та же `timeline` на финиш.

2. Устаревшие поля `wait_upload_s` / `to_guaranteed_s` можно оставить как алиасы на переходный период или убрать — в UI использовать только `timeline`.

## Дашборд [`Output/iCloudBench/bench.html`](Output/iCloudBench/bench.html)

Таблица **по одной строке на файл** (размер / имя):

| Колонки | Содержание |
|---------|------------|
| Статус | `stage` badge |
| Копирование | `durations.copy_s`; «до t» = `copy_end_s` |
| Заливка | `durations.upload_s`; «в облаке t» = `cloud_at_s` |
| Локаль снята | `durations.after_cloud_s`; «t» = `guaranteed_at_s` |
| Итого от копирования | `total_s` или live `now_since_copy_s` |
| Сигналы | `isz / logical_bytes`, `local_bytes`, `dataless` |

Для **текущего** файла — горизонтальная **шкала-сегменты** (0…`now_since_copy_s`): copy (жёлтый) → upload (синий) → между cloud и guaranteed (серый «локаль ещё на диске») → done (зелёный). Подписи: `0 s`, `copy_end`, `cloud`, `guaranteed`.

Стиль — как [`Output/Bench/bench.html`](Output/Bench/bench.html); poll `./status.json` раз в 1 с.

## [`scripts/icloud_bench_web.py`](scripts/icloud_bench_web.py)

Без изменений по API для стадий (достаточно статики + `status.json`). По плану: порт **8793**, `/api/upload/status` — проброс `read_upload_status_file` для контекста bird (≥100 МБ).

## Документация

В `docs/icloud-upload-bench.md`: расшифровка `timeline`, что все `*_at_s` — **секунды от старта копирования**, не wall-clock.

## Проверка

1. `--limit-sizes 2` с `--open`: в таблице видны растущие `now_since_copy_s`, затем фиксированные `copy_end_s`, `cloud_at_s`, `guaranteed_at_s`.
2. Файл ≥100 МБ: заливка может быть долгой — сегмент upload растёт, `isz` обновляется.
3. Сравнить с offload: «в облаке» ≈ `isUploaded`, «локаль снята» ≈ dataless после evict.