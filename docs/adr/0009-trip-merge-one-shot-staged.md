# Склейка поездки: one-shot со staged, без tiered

**Контекст:** исследование Bench2 (`scripts/bench2_tiered_merge.py`) сравнило один ffmpeg `concat -c copy` с внутреннего staged против схемы «мини-merge → чанки на внешний APFS → финальный concat». Замеры на **30 клипах** (~7.5 GB staged, `--skip-stage`), матрица batch 5/10/15, публикация чанков на `kingston-cuthbert`.

**Решение:** для **шага 1** (поездка одной камеры) при данных уже во **внутреннем** staged кэше использовать **one-shot**: один concat во внутренний scratch (`bench2`/`bench` merge out), затем **один** перенос готового mp4 на медиа-том. **Не** дробить поездку на батчи с промежуточными чанками на USB по умолчанию.

**Данные (2026-12-27):**

| Стратегия | wall_s (30 clips) | Узкое место |
|-----------|------------------|-------------|
| one-shot | ~26 | ffmpeg concat ~25 с |
| tiered batch 5/10/15 | ~200–205 | перенос чанков на USB ~165 с (~80% wall); финальный merge ~15–19 с |

Источник: [`Output/Bench2/LATEST.md`](../../Output/Bench2/LATEST.md), [`Output/Bench2/results_latest.json`](../../Output/Bench2/results_latest.json).

**Considered:** tiered для снижения пика диска на внутреннем SSD (отвергнуто как цель Bench2 — приоритет **суммарного wall time**; tiered увеличивает I/O на USB); мелкие батчи для «ускорения ffmpeg» (отвергнуто — ffmpeg и так ~20 с, batch size почти не меняет wall).

**Исключение:** tiered допустим **осознанно**, если нужны **промежуточные** куски на внешнем диске до конца логической поездки (например долгая сессия и риск обрыва до финала) — не как замена one-shot ради скорости.

**Consequences:** решение относится к **бенчам** и stage в `~/Library/Caches/023_AutoPilot`, не к полному проходу YouTube (~50+ GB дуо) — см. [ADR 0014](0014-media-root-from-paths-config.md) и [ADR 0013](0013-aligned-segmented-dual.md). Временный `concat_normal_run.py` остаётся на модели **один concat** с SD; stage + one-shot + publish — см. [`paths.json`](../../paths.json) `bench.split_stage_out`. Повторные прогоны tiered только через Bench2 (:8792) для регрессий, не в основном пайплайне.