---
name: Bench web dashboard
overview: "Живая веб-страница бенча в отдельном `Output/Bench/`: скрипт пишет туда `status.json`, HTTP на этом каталоге показывает прогресс и сравнение ffmpeg vs mp4_merge. Описание и результаты замера остаются в `Input/Bench/`."
todos:
  - id: status-json
    content: Писать Output/Bench/status.json из bench_mp4_merge_vs_ffmpeg.py на каждой фазе и по клипам stage
    status: completed
  - id: bench-html
    content: "Сверстать Output/Bench/bench.html: фазы, прогресс-бары, карточки сравнения, poll 1s"
    status: completed
  - id: bench-web
    content: scripts/bench_web.py — HTTP :8791 на Output/Bench + флаг --open в бенче
    status: completed
  - id: docs
    content: Обновить Input/Bench/README.md и корневой README (Input = метод/results, Output = web)
    status: completed
isProject: false
---

# Веб-страница бенча (прогресс + метрики)

## Разделение каталогов

| Каталог | Роль |
|---|---|
| [`Input/Bench/`](Input/Bench/) | описание бенча, `bin/mp4_merge`, `work/` (stage/out), `results_*.json`, `LATEST.md` |
| [`Output/Bench/`](Output/Bench/) | **только web**: `bench.html`, живой `status.json`, копия `results_latest.json` для страницы |

HTTP-сервер кормится **только** из `Output/Bench/` (порт **8791**).

```mermaid
flowchart LR
  bench[bench_mp4_merge_vs_ffmpeg.py]
  inputBench[Input/Bench results work]
  outBench[Output/Bench]
  page[bench.html]
  browser[Browser]
  bench --> inputBench
  bench -->|status.json plus results_latest| outBench
  browser -->|poll 1s| page
  page -->|GET from Output/Bench| outBench
```

## Изменения в бенч-скрипте

Файл: [`scripts/bench_mp4_merge_vs_ffmpeg.py`](scripts/bench_mp4_merge_vs_ffmpeg.py)

- `web_dir` по умолчанию = `Output/Bench/` (создать при старте).
- `write_status(web_dir, payload)` → атомарно `Output/Bench/status.json`.
- Поля статуса:
  - `phase`: `idle | staging | ffmpeg | mp4_merge | done | error`
  - `updated_at`, `run`, `camera`, `clips_total`, `bytes_total`
  - `stage`: `{i, n, bytes_done, elapsed_s, MB_s, current_name}`
  - `ffmpeg` / `mp4_merge`: `{state, elapsed_s, out_bytes, MB_s, pct?}`
  - `result_summary` после финиша
- Stage: обновлять статус каждый клип.
- Merge: фоновый опрос размера выхода ~0.5 с; у `mp4_merge` парсить `Merging... XX%` из stderr при наличии.
- На финише: писать `Input/Bench/results_*.json` + `LATEST.md` как сейчас, **и** копировать `results_latest.json` в `Output/Bench/` для страницы.
- `--open`: поднять сервер на `Output/Bench` и открыть браузер.

## Страница и сервер

- Новый [`Output/Bench/bench.html`](Output/Bench/bench.html):
  - карточки: clips / GB / phase / winner
  - 3 прогресс-бара: Stage · ffmpeg · mp4_merge
  - бок о бок время и MB/s; после done — speedup
  - poll `./status.json` + `./results_latest.json` каждую 1 с; стоп при `done|error`
- Новый [`scripts/bench_web.py`](scripts/bench_web.py): HTTP на **`Output/Bench`**, порт 8791, URL `http://127.0.0.1:8791/bench.html`.

Стиль CSS — как в `sd_card_map.py` (`--bg`, `--panel`, `--accent`).

## Документация

- [`Input/Bench/README.md`](Input/Bench/README.md): секция Web → `Output/Bench/`, команды `bench_web.py` / `--open`.
- [`README.md`](README.md): одна строка — web dashboard в `Output/Bench/`.

## Проверка

1. `python3 scripts/bench_web.py --open` — страница из `Output/Bench`.
2. Smoke: `python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --limit 5 --open` — фазы на странице; results по-прежнему в `Input/Bench/`.
