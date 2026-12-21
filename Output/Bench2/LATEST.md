# Bench2 — one-shot (run 1 Front, 104 клипа)

**Статус:** merge измерен; полный архив на SSD — вручную, когда хост свободен (см. ниже).

| Фаза | сек | MB/s (eff.) |
|------|-----|-------------|
| final_merge (ffmpeg −c copy) | **138.1** | 171.8 |
| publish → kingston (22 GB copy) | **477.2** | ~50 |
| **wall one-shot** | **616.0** | |

Артефакт merge (целый): `~/Library/Caches/023_AutoPilot/bench2/work/out/bench2_run1_104.mp4`

JSON: `results_one_shot.json`, `results_latest.json` (после прогона).

**Tiered/matrix:** не запускались после подвисания хоста (двойное копирование 22 GB). Когда машина в норме:

```bash
# только тайминги, без финального publish 22 GB на USB
nice -n 10 python3 scripts/bench2_tiered_merge.py --run 1 --strategy matrix \
  --batch-sizes 5,10,20,50 --skip-stage --no-delete-staged --no-keep-outputs
```

Один раз залить на SSD (не параллельно с бенчом):

```bash
cp ~/Library/Caches/023_AutoPilot/bench2/work/out/bench2_run1_104.mp4 \
  /Volumes/kingston-cuthbert/AutoPilot/bench2/work/out/
```