---
name: Bench UI sync
overview: Привести дашборд бенча к текущему раннеру (порядок merge и повторный stage с SD перед каждым тестом) и закрепить правило, чтобы следующие изменения архитектуры сразу попадали в веб.
todos:
  - id: ui-timeline
    content: "bench.html: timeline restage, state-based progress, host stage_<tool>, live restage_for"
    status: completed
  - id: rule-readme
    content: Rule bench-ui-sync.mdc + short README note
    status: completed
  - id: verify-ui
    content: Check launch API and dashboard against status fields
    status: completed
isProject: false
---

# Синхронизация веб-дашборда с архитектурой бенча

Цель: UI показывает то, что реально делает раннер, и при следующих правках `scripts/bench_*.py` дашборд обновляется в том же изменении. Фоновый демон не нужен — слежение через правило проекта и правку UI по фактическим полям `status.json` / `bench_launch.json`.

## Что уже совпадает

- Переключатель **первым** (`ffmpeg` / `mp4_merge`) и кнопка **SD перед каждым** пишут `first` и `restage_each` в [scripts/bench_web.py](scripts/bench_web.py) → [scripts/bench_work.py](scripts/bench_work.py) → `--first` / `--restage-each` в [scripts/bench_mp4_merge_vs_ffmpeg.py](scripts/bench_mp4_merge_vs_ffmpeg.py).
- Полоски ffmpeg / mp4_merge меняют порядок по `first`.

## Точки в коде

- [Output/Bench/bench.html](Output/Bench/bench.html) `renderProgress`: stage всегда 100% вне фазы `staging` (около строки 522); ffmpeg 100% при фазе `mp4_merge` (около 540); merge 100% только при `done` (около 546) — асимметрия.
- Там же `renderHostCharts` / `renderHost`: фиксированный список `stage`, `ffmpeg`, `mp4_merge` (около 568 и 662).
- Раннер: `do_stage(..., for_tool)` пишет `restage_for` и `host_stats["stage_"+tool]` в [scripts/bench_mp4_merge_vs_ffmpeg.py](scripts/bench_mp4_merge_vs_ffmpeg.py) (около 768–851 и цикл 1088–1094).

## Расхождения (править в [Output/Bench/bench.html](Output/Bench/bench.html))

Раннер при `restage_each` делает цикл: `do_stage(force=True, for_tool=…)` → merge, и кладёт в статус `restage_for`, `stage.for_tool`, а в host — `stage_ffmpeg` / `stage_mp4_merge` (поверх общего `stage`).

UI этого не показывает:

- Одна полоска stage. После ухода фазы со `staging` она сразу считается 100%, хотя перед вторым тестом будет ещё полная копия с SD.
- Прогресс ffmpeg считается 100%, если фаза уже `mp4_merge`, даже когда ffmpeg ещё не запускался (`--first mp4_merge`). Нужно опираться на `state` инструмента (`pending` / `running` / `done`), не на соседнюю фазу.
- Графики и таблица хоста жёстко `stage | ffmpeg | mp4_merge` и не читают `stage_<tool>`.
- Подпись «Сейчас» не говорит, перед каким тестом идёт повторный stage (`restage_for`).

## Поведение UI

- Режим без restage: как сейчас — один stage, затем два merge в порядке `first`.
- Режим restage: таймлайн `stage → tool → stage → tool` с подписью «SD перед ffmpeg» / «SD перед mp4_merge». Активный stage сбрасывает полоску и показывает клип/MB/s этого прохода.
- Карточки и note: `first` и `restage_each` видны и во время прогона, не только в кнопках.
- Host: при restage две строки/графика stage (`stage_ffmpeg`, `stage_mp4_merge`); иначе одна `stage`.

## Правило на будущее

Файл [.cursor/rules/bench-ui-sync.mdc](.cursor/rules/bench-ui-sync.mdc) (globs: `scripts/bench_*.py`, `Output/Bench/bench.html`):

- Новое поле статуса, флаг запуска или фаза в раннере → тот же коммит/правка обновляет дашборд (кнопка или отображение прогресса/host).
- Процент и «готово» только из `state` инструмента.
- Коротко дописать [Input/Bench/README.md](Input/Bench/README.md): что показывает UI в режиме restage.

## Статус

- Контракт UI: [Input/Bench/README.md](Input/Bench/README.md), [.cursor/rules/bench-ui-sync.mdc](.cursor/rules/bench-ui-sync.mdc).
- `bench.html`: `toolProgressPct` / `stageProgressPct`, timeline restage, host `stage_<tool>`, подпись «Stage SD → кэш», пути `stage_dir` / `out_dir`.
- Раскладка stage/out: [paths.json](paths.json), `split_stage_out` (кэш + SSD).

## Рецепт правки

В `renderProgress` процент инструмента только из `state`: `done` → 100, `pending` → 0, `running` → `pct` или `out_bytes / bytes_total` (не выше 99). Не смотреть на соседнюю фазу.

При `restage_each` два шага stage в `#run-timeline`: порядок `stage(first) → tool(first) → stage(second) → tool(second)`. Подпись «SD перед ffmpeg» / «SD перед mp4_merge». Активный проход — `phase === "staging"` и `restage_for` или `stage.for_tool`. Второй stage на 0, пока первый инструмент не `done` и сейчас не его staging.

Host: если `restage_each`, ряды `stage_ffmpeg`, `stage_mp4_merge` плюс оба инструмента. Пока идёт staging, живые точки всё ещё в ключе `stage` — рисовать их на графике текущего `restage_for`. Без флага оставить один `stage`.

`fallbackActivity` и карточки: показывать `restage_for`, `first`, `restage_each`.

Правило `.cursor/rules/bench-ui-sync.mdc`: новое поле или фаза в `scripts/bench_*.py` обновляет `bench.html` в той же правке; «готово» только из `state`.

## Проверка

- Сверить поля, которые пишет `push()` / `bench_launch.json`, с тем, что читает `bench.html`.
- Открыть http://127.0.0.1:8791/bench.html: переключатели `first` и restage, порядок полосок, подписи. Если прогон не идёт — проверить разметку и ответ `/api/bench/launch`, не ждать полного merge.
