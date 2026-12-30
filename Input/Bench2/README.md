# Bench2: one-shot vs tiered merge

Сравнение стратегий склейки поездки (**ffmpeg concat -c copy**) на staged Normal-run. По умолчанию **30 клипов** (`limit` в `bench2_launch.json`); полный run — `--limit 0` (≈104 клипа). Bench1 ([`../Bench/README.md`](../Bench/README.md)) — A/B mp4_merge vs ffmpeg; Bench2 — **one-shot** против **батчей** с промежуточными чанками на внешнем APFS.

## Диски

| Этап | Где |
|------|-----|
| Stage (опционально) | По умолчанию **общий** с Bench1: `bench/work/staged` в `bench.cache_root` (`paths.json` → `bench2.share_stage_with_bench1`) |
| Merge scratch | `~/Library/Caches/023_AutoPilot/bench2/work/out` |
| Чанки | `{media}/bench2/work/chunks/` на `kingston-cuthbert` |
| Итог | `{media}/bench2/work/out/` |

**Нагрузка:** publish one-shot на полном run копирует ~22 GB на USB (~8 мин). Короткий протокол (30 клипов, ~7–8 GB) быстрее. Для tiered/matrix по умолчанию `keep_outputs: false` (без финальной заливки всего mp4 на USB; чанки tiered всё равно уезжают на Kingston).

## Запуск

```bash
# дашборд
./scripts/open_bench2_web.sh
# http://127.0.0.1:8792/bench2.html  — limit 30 / «все», matrix batch 5·10·15

# CLI (короткий протокол)
python3 scripts/bench2_tiered_merge.py --run 1 --limit 30 --strategy one-shot --skip-stage
python3 scripts/bench2_tiered_merge.py --run 1 --limit 30 --strategy tiered --batch-size 10 --skip-stage --no-keep-outputs
python3 scripts/bench2_tiered_merge.py --run 1 --limit 30 --strategy matrix \
  --batch-sizes 5,10,15 --skip-stage --no-delete-staged --no-keep-outputs
```

Полный run (как раньше): добавьте `--limit 0` и при matrix `--batch-sizes 5,10,20,50`.

## Артефакты

| Путь | Что |
|------|-----|
| `Output/Bench2/` | `bench2.html`, `status.json`, `results_*.json`, `LATEST.md` |
| `Output/Bench2/bench2_launch.json` | параметры перезапуска с UI (`limit`, `batch_sizes`, …) |

Перезапуск с дашборда: `python3 scripts/bench2_work.py --restart` или кнопка «Перезапуск». Сводка wall time: `python3 scripts/bench2_merge_results.py`.

## Стратегия (итог исследования)

Зафиксировано в [`docs/adr/0009-trip-merge-one-shot-staged.md`](../../docs/adr/0009-trip-merge-one-shot-staged.md): для минимального wall time на staged — **one-shot** + один publish; tiered имеет смысл только если нужны промежуточные чанки на внешнем диске до конца поездки. Цифры: [`Output/Bench2/LATEST.md`](../../Output/Bench2/LATEST.md).