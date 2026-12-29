# Bench — выходы и дашборд

| URL | http://127.0.0.1:8791/bench.html |
|---|---|

## Каталог

| Путь | Что |
|---|---|
| `bench.html`, `status.json`, `results_latest.json` | веб-дашборд |
| `results_*.json`, `LATEST.md` | замеры A/B |
| `host_series/`, `host/` | графики нагрузки |
| `bench_launch.json`, `bench_run.log`, `bench_control.json` | управление |

Тяжёлые клипы **не в репо** — смотреть здесь:

| Путь | Что |
|---|---|
| `~/Library/Caches/023_AutoPilot/bench/work/staged/` | копии клипов с SD |
| `~/Library/Caches/023_AutoPilot/bench/work/out/` | временная склейка |
| `/Volumes/kingston-cuthbert/AutoPilot/bench/work/out/` | сохранённые `ffmpeg_*.mp4`, `mp4merge_*.mp4` |

Пути задаются в [`paths.json`](../../paths.json), подробности — в [`Input/Bench/README.md`](../../Input/Bench/README.md). Тесты: `AUTOPILOT_MEDIA_ROOT`.

Бинарник `mp4_merge`: [`Input/Bench/bin/`](../../Input/Bench/bin/).

```bash
python3 scripts/bench_web.py --ensure --open
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --open
open /Volumes/kingston-cuthbert/AutoPilot/bench/work
```

Перезапуск с кнопки на странице чистит cache `staged/` и `out/`, затем новый прогон с SD.