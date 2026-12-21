# Bench2: one-shot vs tiered merge

Сравнение стратегий склейки поездки (**ffmpeg concat -c copy**) на одном staged Normal-run (~100 клипов). Bench1 ([`../Bench/README.md`](../Bench/README.md)) — A/B mp4_merge vs ffmpeg; Bench2 — **one-shot** против **батчей** с промежуточными чанками на внешнем APFS.

## Диски

| Этап | Где |
|------|-----|
| Stage (опционально) | По умолчанию **общий** с Bench1: `bench/work/staged` в `bench.cache_root` (`paths.json` → `bench2.share_stage_with_bench1`) |
| Merge scratch | `~/Library/Caches/023_AutoPilot/bench2/work/out` |
| Чанки | `{media}/bench2/work/chunks/` на `kingston-cuthbert` |
| Итог | `{media}/bench2/work/out/` |

**Нагрузка:** publish one-shot копирует ~22 GB на USB (~8 мин). Не запускайте второй `cp`/бенч поверх — забьёт диск и может подвесить Mac. Для сравнения tiered используйте `--no-keep-outputs` (без финального publish).

## Запуск

```bash
# дашборд
./scripts/open_bench2_web.sh
# http://127.0.0.1:8792/bench2.html

# CLI (когда нужен прогон)
python3 scripts/bench2_tiered_merge.py --run 1 --strategy one-shot --open
python3 scripts/bench2_tiered_merge.py --run 1 --strategy tiered --batch-size 10 --skip-stage
python3 scripts/bench2_tiered_merge.py --run 1 --strategy matrix --batch-sizes 5,10,20,50 --skip-stage
```

## Артефакты

| Путь | Что |
|------|-----|
| `Output/Bench2/` | `bench2.html`, `status.json`, `results_*.json`, `LATEST.md` |
| `Output/Bench2/bench2_launch.json` | параметры перезапуска с UI |

Перезапуск с дашборда: `python3 scripts/bench2_work.py --restart` или кнопка «Перезапуск».