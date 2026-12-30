---
name: Hierarchical merge research
overview: "Bench2: раннер + дашборд :8792 (как Bench1) для сравнения one-shot vs tiered merge (~100 staged клипов); публикация чанков/итога на kingston-cuthbert APFS. Baseline one-shot ~91 с — Output/Bench/results_latest.json."
todos:
  - id: paths-bench2
    content: "paths.json: блок bench2 (cache_subdir, chunks на kingston); autopilot_paths helpers"
    status: completed
  - id: bench2-work
    content: "scripts/bench2_work.py: dirs, launch/restart/clean, publish chunks (по образцу bench_work)"
    status: completed
  - id: bench2-runner
    content: "scripts/bench2_tiered_merge.py: стратегии A0/A1/B/B′, status.json, host_load, results → Output/Bench2/"
    status: completed
  - id: bench2-web
    content: "Output/Bench2/bench2.html + scripts/bench2_web.py :8792, API /api/bench2/*, open_bench2_web.sh"
    status: completed
  - id: bench2-ui-rule
    content: ".cursor/rules/bench2-ui-sync.mdc — контракт status/launch ↔ bench2.html"
    status: completed
  - id: restore-staged
    content: "bench2: restage с SD, --no-delete-staged для матрицы; опция reuse stage Bench1"
    status: completed
  - id: run-matrix
    content: "Прогон матрицы с дашборда или CLI; сводка в results_latest + LATEST.md"
    status: completed
  - id: analyze-doc
    content: "Input/Bench2/README.md, ссылка с Bench1 README; кратко ARCHITECTURE.md"
    status: completed
isProject: false
---

# Исследование: одна склейка vs батчи по 10 клипов

**Короткий протокол (2026-12):** Bench2 по умолчанию `--limit 30`, matrix `5,10,15` — см. [`Input/Bench2/README.md`](../../Input/Bench2/README.md).

## Контекст и baseline

### Внешний SSD сейчас (2026-12-22, факт на машине)

| Том | ФС | Роль |
|-----|-----|------|
| **`/Volumes/kingston-cuthbert`** | **APFS** (контейнер на USB‑диске ~512 GB, `disk4`/`disk5s1`) | Медиа-корень AutoPilot — [`paths.json`](paths.json) → `media.volume_mount` |
| `/Volumes/NO NAME` | FAT32 (`disk6`, ~256 GB) | microSD 70mai (источник клипов) |
| `/Volumes/K-DATA`, `/Volumes/K-DATA-2` | — | **Не смонтированы**; отдельная линия iCloud offload ([`scripts/kingston_volumes.py`](scripts/kingston_volumes.py)), **не** путь для `trips/` и bench publish |

Публикация бенча уже идёт на APFS: например `publish_dir` = `/Volumes/kingston-cuthbert/AutoPilot/bench/work/out` ([`Output/Bench/bench_launch.json`](Output/Bench/bench_launch.json)). Устаревшие упоминания **ExFAT / K-DATA-2** в [`docs/adr/0001-media-root-on-k-data-2.md`](docs/adr/0001-media-root-on-k-data-2.md) и части ARCHITECTURE к текущему медиа-тому не относятся — канонический mount см. [`paths.json`](paths.json) и [`scripts/autopilot_paths.py`](scripts/autopilot_paths.py).

Запись на `kingston-cuthbert` **не** проходит через guard `under_kingston_data()` (он только для смонтированных K-DATA*).

Сейчас в проекте два связанных, но разных потока:

| Поток | Скрипт | Диски |
|--------|--------|--------|
| **Прод** | [`scripts/concat_normal_run.py`](scripts/concat_normal_run.py) — один `ffmpeg concat -c copy` с SD | выход в `trips/` на **`media.volume_mount`** (`kingston-cuthbert/AutoPilot`) |
| **Bench** | [`scripts/bench_mp4_merge_vs_ffmpeg.py`](scripts/bench_mp4_merge_vs_ffmpeg.py) | stage + merge на внутреннем [`paths.json`](paths.json) `bench.cache_root`; готовый mp4 → `publish_dir` на внешнем APFS ([`Input/Bench/README.md`](Input/Bench/README.md)) |

Замер **2026-12-09**, run 1 Front, **104 клипа**, **~25.7 GB** staged ([`Output/Bench/results_latest.json`](Output/Bench/results_latest.json)):

- **Stage SD→кэш:** ~209 с (~127 MB/s) — не часть сравнения merge-стратегий при `--skip-stage`.
- **ffmpeg one-shot** (внутренний диск): **~91 с**, ~292 MB/s effective.
- **mp4_merge one-shot:** ~131 с.

Исследование ограничено **staged** (как выбрали): один раз заполнить `staged/`, дальше менять только алгоритм склейки + переносы на внешний том.

```mermaid
flowchart TB
  subgraph baseline [Baseline_one_shot]
    S1[staged_104_clips]
    S1 --> M1[ffmpeg_concat_copy]
    M1 --> O1[trip.mp4_internal]
    O1 --> P1[move_to_kingston_APFS]
  end
  subgraph tiered [Tiered_example_N10]
    S2[staged_10_clips]
    S2 --> M2[mini_merge]
    M2 --> C[chunk_on_internal]
    C --> X[move_chunk_external]
    X --> S2
    X --> F[final_merge_11_chunks]
    F --> O2[trip.mp4]
  end
```

## Гипотеза (приоритет wall time)

**Одношаговая склейка на внутреннем кэше должна выигрывать по времени** у двухуровневой схемы с промежуточным архивом на внешнем SSD, потому что:

1. **Stream copy всё равно переписывает байты** — каждый уровень merge ≈ полный проход read+write по объёму участника; батчи дают **~2× I/O** на теле поездки (L1: клипы→чанки, L2: чанки→итог) плюс накладные старты ffmpeg.
2. **Переносы чанков** на внешний том (`publish_bench_output` / `shutil.move` на **APFS по USB**) — меньше штраф, чем у старого ExFAT, но всё равно **~V байт** лишнего трафика между внутренним и USB; при ~11 чанках по ~2.3 GB ориентир — **десятки секунд** (нужно замерить `r_ext` на APFS, в baseline stage писал в кэш ~128–149 MB/s с SD, one-shot merge на внутреннем ~292 MB/s).
3. **Финальный merge** либо читает чанки **с `kingston-cuthbert`** (USB read, часто ниже внутреннего APFS), либо **re-stage** чанков на внутренний — ещё один полный проход по ~25 GB.

Иерархия имеет смысл в первую очередь при **жёстком лимите внутреннего места** (пик staged+out ~2× размер поездки, для ~25 GB это ~50 GB на внутреннем при one-shot). Вы выбрали **wall time**, поэтому ожидаемый вывод: **оставить one-shot internal merge + один `publish`**, как сейчас в bench; батчи — только если места не хватает, с количественной оценкой «сколько секунд платим».

## Стратегии для сравнения

Все прогоны: **ffmpeg** `concat` + `-c copy` + `+faststart` (как [`concat_normal_run.py`](scripts/concat_normal_run.py) и bench); **mp4_merge** опционально только для one-shot reference (уже медленнее ffmpeg в baseline).

| ID | Описание | Что входит в `wall_s` |
|----|----------|------------------------|
| **A0** | One-shot, out на внутреннем, затем `publish_bench_output` | merge + 1× move итога |
| **A1** | One-shot, out сразу на внешний APFS (`bench.split_stage_out: false` legacy: `staged/` и `out/` под `{media}/bench/work/`) | merge пишет на USB APFS (контроль: проигрыш vs internal merge ~292 MB/s) |
| **B(N)** | Двухуровень: батчи по **N** клипов (N ∈ {5, 10, 20, 50}) | Σ mini-merge + Σ move chunk→external + delete staged batch + final merge + move итога |
| **B′(N)** | То же, но **final merge читает чанки с `kingston-cuthbert`** (без re-stage) | замерить sustained read APFS/USB при concat |

Для каждой стратегии: `ffprobe` duration/size, сравнение с `source_duration_sec_sum` (допуск как в bench).

**Не включать в матрицу:** полный re-stage с SD между батчами — это другая задача (SD bottleneck ~120 MB/s).

## Bench2: раннер + веб (аналог Bench1)

**Bench1** ([`scripts/bench_mp4_merge_vs_ffmpeg.py`](scripts/bench_mp4_merge_vs_ffmpeg.py)) остаётся A/B ffmpeg vs mp4_merge. **Bench2** — отдельный продукт для исследования стратегий склейки; общие клипы можно брать из того же SD/run, но артефакты и UI не смешиваем.

### Раскладка каталогов

| Назначение | Путь |
|------------|------|
| UI + JSON (git) | [`Output/Bench2/`](Output/Bench2/) — `bench2.html`, `status.json`, `bench2_launch.json`, `results_*.json`, `LATEST.md`, `host_series/` |
| Документация | [`Input/Bench2/README.md`](Input/Bench2/README.md) |
| Внутренний кэш | `~/Library/Caches/023_AutoPilot/bench2/work/` — `staged/` (опционально), `out/` (scratch merge) |
| Внешний APFS | `{media}/bench2/work/chunks/` — промежуточные mp4; `{media}/bench2/work/out/` — итоговые поездки |
| Stage с SD | по умолчанию **тот же** каталог, что Bench1: `bench.stage_subdir` (уже заполнен после bench) или свой `bench2/.../staged` + флаг `--share-stage-with-bench1` |

Расширить [`paths.json`](paths.json) блоком `bench2` (зеркало `bench`: `cache_root` наследует корень, `stage_subdir`, `merge_out_subdir`, `chunks_subdir`, `publish_subdir`).

### Раннер [`scripts/bench2_tiered_merge.py`](scripts/bench2_tiered_merge.py)

- CLI как у bench: `--run`, `--camera`, `--limit`, `--mount`, `--skip-stage`, `--open`, `--web-port` (default **8792**).
- Стратегии: `--strategy one-shot | tiered | matrix` + `--batch-size N`, `--final-read internal|external` (B vs B′), `--write-out internal|external` (A0 vs A1).
- Логика merge: [`concat_normal_run.py`](scripts/concat_normal_run.py) + [`bench_host_stats.py`](scripts/bench_host_stats.py) (как bench1).
- Вспомогательный модуль [`scripts/bench2_work.py`](scripts/bench2_work.py): `resolve_bench2_dirs()`, `publish_bench2_output()`, `restart_bench2()`, clean chunks/out — по образцу [`bench_work.py`](scripts/bench_work.py), без привязки к `ffmpeg`/`mp4_merge` A/B.
- Tiered: цикл `batch_i` → mini-merge → move chunk на внешний → unlink staged batch (если не `--no-delete-staged`) → … → `final_merge` → publish.
- Пишет **`Output/Bench2/status.json`** каждую секунду (poll UI); по завершении `results_latest.json` + timestamp-копия. **Не** перезаписывает `Output/Bench/results_*`.

### Веб (аналог [`Output/Bench/bench.html`](Output/Bench/bench.html))

[`scripts/bench2_web.py`](scripts/bench2_web.py) — отдельный процесс, **порт 8792** (Bench1 остаётся 8791), pidfile `Output/Bench2/bench2_web.pid`.

| Endpoint | Назначение |
|----------|------------|
| `GET /bench2.html` | дашборд |
| `GET /status.json` | фаза, прогресс (как bench1) |
| `GET /api/bench2/launch` | `bench2_launch.json` |
| `POST /api/bench2/settings` | `strategy`, `batch_size`, `final_read`, `matrix_sizes[]`, `share_stage` |
| `POST /api/bench2/restart` | stop runner + clean + `bench2_tiered_merge.py` с launch |
| `POST /api/bench2/pause` | опционально, если раннер поддерживает паузу между фазами матрицы |
| `GET /api/bench2/live` | live host series (если подключим тот же snapshot-паттерн, что `bench_live_snapshot`) |

**UI (bench2.html):** тот же UX-скелет, что bench1 — poll 1 с, полоса фаз, таблица host_load, графики из `host/`, блок путей (`stage_dir`, `chunks_dir`, `publish_dir`), кнопка «Перезапуск», селекты настроек.

**Контракт `status.json` (минимум для UI):**

- `phase`: `idle` \| `stage` \| `mini_merge` \| `chunk_publish` \| `final_merge` \| `publish` \| `matrix` \| `done`
- `strategy`, `batch_size`, `final_read`, `matrix` (`index`, `total`, `sizes`)
- `stage`: `{ i, n, copy_mb_s_* }` — если stage включён
- `batch`: `{ index, total, clips_in_batch, chunk_name, seconds, MB_s }`
- `final`: `{ state, pct, out_bytes, seconds, MB_s }`
- `wall_total`, `phases_s` (разбивка для сравнения A0 vs B)
- `host_stats` / `host_live` — те же ключи фаз, что генерирует `bench_host_stats`
- `input`, `stage_dir`, `merge_dir`, `chunks_dir`, `publish_dir`

Правило синка: [`.cursor/rules/bench2-ui-sync.mdc`](.cursor/rules/bench2-ui-sync.mdc) (копия идеи [`bench-ui-sync.mdc`](.cursor/rules/bench-ui-sync.mdc)).

Shell: `scripts/open_bench2_web.sh` / `.command` по образцу [`scripts/open_bench_web.sh`](scripts/open_bench_web.sh).

```mermaid
flowchart LR
  subgraph repo [Output_Bench2]
    HTML[bench2.html]
    ST[status.json]
    WEB[bench2_web.py_8792]
  end
  subgraph runner [bench2_tiered_merge.py]
    R[ffmpeg_tiered]
  end
  HTML -->|poll| ST
  WEB -->|restart/settings| runner
  R -->|write| ST
```

### Запуск

```bash
# веб
./scripts/open_bench2_web.sh   # http://127.0.0.1:8792/bench2.html

# CLI + браузер
python3 scripts/bench2_tiered_merge.py --run 1 --strategy tiered --batch-size 10 --open

# матрица (один прогон, restage между tiered если удаляли staged)
python3 scripts/bench2_tiered_merge.py --run 1 --strategy matrix --batch-sizes 5,10,20,50
```

Между **tiered** прогонами с удалением staged: `--restage` или `--restore-staged-from-sd` в bench2; для матрицы без удаления — `--no-delete-staged` (меряем время merge+transfer при полном staged, пик диска завышен — пометить в JSON).

## Аналитическая модель (сверка с замерами)

Для поездки объёма **V** (байты), **k** батчей уровня 1, скорости **r_in** (internal merge), **r_ext** (read/write на внешний APFS/USB), **r_pub** (move чанков/итога):

\[
T_{\text{tiered}} \approx \underbrace{\frac{V}{r_{\text{in}}} \cdot 2}_{\text{L1+L2 copy pass}} + \underbrace{k \cdot t_{\text{ffmpeg\_start}}}_{\text{overhead}} + \underbrace{\frac{V}{r_{\text{ext}}} \cdot \alpha}_{\text{переносы чанков}} + \underbrace{\frac{V}{r_{\text{read\_ext}}}}_{\text{если final с внешнего}}
\]

Подставить из JSON: `V≈26.5e9`, `T_one_shot≈91s` ⇒ `r_in≈290 MB/s`. **r_ext** взять из фаз tiered (move chunk, A1 merge-on-external), не из устаревших допущений ExFAT. Сравнить предсказание с фактом для N=10; отклонение объяснить faststart, APFS CoW/metadata, удалением staged.

## Критерии решения (wall time)

| Результат | Рекомендация для пайплайна |
|-----------|----------------------------|
| **A0 быстрее всех B(N)** на ≥10% | Прод/step-1 и bench: **one-shot internal**, один publish; tiered не внедрять |
| Какой-то **B(N)** близок (≤5%) | Зафиксировать как запасной режим только при нехватке места; N = лучший из сетки |
| **A1** конкурентен A0 | Пересмотреть `split_stage_out` только если внутренний диск критичен **и** время сопоставимо |

Документировать итог в **[`Input/Bench2/README.md`](Input/Bench2/README.md)** (основной); в **[`Input/Bench/README.md`](Input/Bench/README.md)** — одна ссылка «см. Bench2». В [`ARCHITECTURE.md`](ARCHITECTURE.md) — 1 абзац после прогона.

## Риски и границы

- **Один run (~104 клипа)** — достаточно для решения по Normal Front; длинные Parking/Event (одна поездка, сотни файлов) — повторить `--run` с max clips при необходимости.
- **ARG_MAX** (~100 файлов OK, README уже отмечает) — при tiered финальный список короткий (k файлов), проблема только у one-shot на тысячах клипов.
- **Publish/chunks:** `kingston-cuthbert/AutoPilot/bench2/work/{chunks,out}/`. Guard `K-DATA*` не блокирует этот том.
- **Два веб-сервера:** 8791 (Bench1) и 8792 (Bench2) — не конфликтуют; можно открыть оба для сравнения baseline merge vs tiered.
- Исследование **не меняет** `concat_normal_run.py` до отдельного решения; при выводе «one-shot wins» прод может остаться SD-direct (отдельный вопрос: optional stage для скорости merge vs один проход с карты).

## Ожидаемый ответ на ваш сценарий (10 → внешний → финал на внутреннем)

При приоритете **времени**: схема «по 10 склеить → выгрузить на внешний → собрать целое на внутреннем» с высокой вероятностью **медленнее**, чем один concat со staged 104 файлов (~91 с merge против ~180+ с суммарного I/O и переносов). Исследование нужно, чтобы получить **точные секунды и множитель**, а не только модель.