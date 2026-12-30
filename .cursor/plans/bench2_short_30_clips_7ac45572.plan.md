---
name: "Bench2 short 30 clips"
overview: "Сократить Bench2 до 30 клипов на прогон (лимит уже в раннере): дефолты, поле в веб-UI, матрица batch 5/10/15, очистка артефактов от 104-clip прогона и один контролируемый запуск без тяжёлого publish."
todos:
  - id: "work-limit-defaults"
    content: "bench2_work: default limit=30, batch_sizes [5,10,15], update_launch_settings(limit=)"
    status: pending
  - id: "web-api-limit"
    content: "bench2_web: POST /api/bench2/settings принимает limit"
    status: pending
  - id: "bench2-html-limit"
    content: "bench2.html: контрол limit + отображение в launch/статусе"
    status: pending
  - id: "bench2-ui-rule"
    content: "bench2-ui-sync.mdc: limit в контракте launch"
    status: pending
  - id: "readme-short-protocol"
    content: "Input/Bench2/README + при необходимости hierarchical plan: 30 клипов, matrix 5/10/15"
    status: pending
  - id: "run-clean-matrix"
    content: "Agent mode: clean старых chunks/out, spawn matrix limit 30, merge_results + LATEST"
    status: pending
isProject: false
---

# Bench2: короткий прогон на 30 клипов

## Контекст

Флаг **`--limit`** уже режет список клипов до N первых файлов run 1 Front:

```496:497:scripts/bench2_tiered_merge.py
    if args.limit > 0:
        run_clips = run_clips[: args.limit]
```

[`bench2_work.spawn_bench2`](scripts/bench2_work.py) пробрасывает `launch.limit` в CLI; в [`enrich_launch_config`](scripts/bench2_work.py) сейчас `limit` по умолчанию **0** (все клипы). В [`bench2_launch.json`](Output/Bench2/bench2_launch.json) тоже `"limit": 0` → фактически 104 клипа.

Веб **не показывает** и **не меняет** `limit` ([`update_launch_settings`](scripts/bench2_work.py) не принимает `limit`; в [`bench2.html`](Output/Bench2/bench2.html) нет контрола).

**Оценка длительности (30 клипов, ~7–8 GB staged, `--skip-stage`):**

| Стратегия | Порядок величины |
|-----------|------------------|
| one-shot merge | ~40–50 с merge + опционально publish |
| tiered batch 5 | 6 мини-merge + 6 USB chunk + final |
| matrix 5+10+15 | ~3× tiered, но без 21+11 чанков как при 104 |

Матрица: **5, 10, 15** (6 + 3 + 2 чанка) — выбрано вами.

```mermaid
flowchart LR
  staged30[staged_first_30_clips]
  staged30 --> oneShot[one-shot_merge]
  staged30 --> tiered[tiered_batches]
  tiered --> chunks[USB_chunks_small]
  chunks --> final[final_concat]
```

## Изменения в коде (маленький дифф)

### 1. Дефолты и API launch

Файл: [`scripts/bench2_work.py`](scripts/bench2_work.py)

- В `enrich_launch_config`: `merged.setdefault("limit", 30)` вместо `0` (только Bench2; Bench1 не трогаем).
- `DEFAULT_BATCH_SIZES` (если есть) или `setdefault("batch_sizes", …)` → **`[5, 10, 15]`** для матрицы.
- `update_launch_settings(...)`: добавить параметр `limit: int | None`, сохранять `max(0, int(limit))` (`0` = без лимита, все клипы run).
- По желанию для коротких прогонов: `setdefault("keep_outputs", False)` чтобы не копировать весь итог на USB по умолчанию (чанки tiered всё равно уезжают на Kingston при `external` read).

Файл: [`scripts/bench2_web.py`](scripts/bench2_web.py)

- В обработчике `POST /api/bench2/settings` принять `limit` из JSON и передать в `update_launch_settings`.

### 2. Веб-UI

Файл: [`Output/Bench2/bench2.html`](Output/Bench2/bench2.html)

- Блок настроек: пресеты **30** / **все (0)** или number input + подпись «клипов (0 = весь run)».
- `renderLaunch()` / `POST settings`: синхронизировать `launch.limit`.
- В шапке статуса показывать `input.clips` из `status.json` (уже пишется раннером).

Правило: [`.cursor/rules/bench2-ui-sync.mdc`](.cursor/rules/bench2-ui-sync.mdc) — добавить `limit` в контракт `bench2_launch.json`.

### 3. Документация

- [`Input/Bench2/README.md`](Input/Bench2/README.md): примеры с `--limit 30`, матрица `--batch-sizes 5,10,15`, оценка времени vs 104 клипа.
- Обновить [`Output/Bench2/LATEST.md`](Output/Bench2/LATEST.md) после прогона (или через `bench2_merge_results.py`).

Файл плана исследования (опционально одна строка): [`.cursor/plans/hierarchical_merge_research_35b04c55.plan.md`](.cursor/plans/hierarchical_merge_research_35b04c55.plan.md) — «короткий протокол 30 клипов».

**Код раннера менять не нужно**, кроме если захотим жёстко валидировать `batch_size <= len(run_clips)` (не обязательно).

## Перед прогоном (ручные шаги в agent mode)

1. **Stage:** при `--skip-stage` нужны файлы для **первых 30** клипов run 1 в [`bench/work/staged`](paths.json) (104 уже есть — достаточно; раннер берёт `run_clips[:30]` и те же имена).
2. **Очистка хвостов 104-clip matrix** (чтобы не путать чанки):
   - `kingston-cuthbert/.../bench2/work/chunks/*`
   - кэш merge `~/Library/Caches/023_AutoPilot/bench2/work/out/*`
   - через существующий `clean` в `bench2_work` / restart с clean — сверить с API дашборда.
3. **SD и Kingston** смонтированы; **не** гонять параллельно тяжёлое копирование на USB ([`LATEST.md`](Output/Bench2/LATEST.md)).

## Запуск (после мержа кода)

Пример launch для дашборда / `bench2_launch.json`:

```json
{
  "limit": 30,
  "strategy": "matrix",
  "batch_sizes": [5, 10, 15],
  "skip_stage": true,
  "delete_staged_batches": false,
  "keep_outputs": false,
  "final_read": "external",
  "write_out": "internal"
}
```

CLI-эквивалент:

```bash
python3 scripts/bench2_tiered_merge.py --run 1 --limit 30 --strategy matrix \
  --batch-sizes 5,10,15 --skip-stage --no-delete-staged --no-keep-outputs
```

После `phase: done`:

```bash
python3 scripts/bench2_merge_results.py   # если matrix JSON перезаписал results_latest
```

Итог: [`Output/Bench2/results_latest.json`](Output/Bench2/results_latest.json), таблица wall time в `LATEST.md`, дашборд :8792.

## Критерий готовности

- В UI видно и меняется **limit 30**; перезапуск пишет в лог `bench2_run1_30_*`.
- Матрица **3/3** (5, 10, 15) завершается с `strategy: matrix` в JSON и сводкой wall_s.
- Документация отражает короткий протокол; старые 104-clip one-shot остаются в `results_one_shot.json` как архив.