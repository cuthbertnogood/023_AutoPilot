# Bench: mp4-merge vs ffmpeg (`-c copy`)

A/B на одном contiguous **Front**-пробеге 70mai (~100 минутных клипов): кто быстрее собирает целый MP4 **без перекодирования**.

## Зачем

После шага 1 (`ffmpeg concat -c copy`) следующий кандидат на ускорение — контейнерный joiner [gyroflow/mp4-merge](https://github.com/gyroflow/mp4-merge) (переписывает `stbl`/`mdat`, сэмплы копирует как есть).

Сравнение честное только **после stage SD→локальный диск**: иначе измеряем скорость ридера (~120 MB/s), а не merge.

## Алгоритм бенча

1. Взять run `N` из `Normal/Front` (по умолчанию `--run 1`, на текущей карте ~104 клипа).
2. **Stage**: `shutil.copyfile` каждого клипа в `/Volumes/K-DATA-2/AutoPilot/bench/work/staged/` (медиа-корень; том должен быть смонтирован). Таймер отдельно; повторный прогон может `--skip-stage`. С `--restage-each` — полная копия с SD **перед каждым** merge.
3. **ffmpeg**: concat demuxer + `-c copy -movflags +faststart` → `…/bench/work/out/ffmpeg_….mp4`.
4. **mp4_merge**: `mp4_merge clip1 … clipN --out …/bench/work/out/mp4merge_….mp4`.
5. `ffprobe` duration + размеры; JSON + `LATEST.md` → `Output/Bench/`.

Бинарник: `Input/Bench/bin/mp4_merge` (v0.1.11 mac-arm64; скрипт скачает сам при отсутствии).

## Запуск

```bash
# smoke (~5 клипов)
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --limit 5 --keep-outputs

# полный Front-run ~100 клипов (нужно ~2× размер клипов свободно на диске на время прогона)
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --keep-outputs

# повтор только merge, без копирования с SD
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --skip-stage

# честный A/B: полная копия с SD перед каждым merge (одинаковый page cache)
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --restage-each --first mp4_merge
```

## Веб (прогресс + метрики)

Живая страница в **[`Output/Bench/`](../Output/Bench/)** — метрики и UI в репо; тяжёлые клипы вне дерева:

| Путь | Что |
|---|---|
| `Output/Bench/bench.html` | дашборд (poll 1 с) |
| `Output/Bench/status.json` | фаза, прогресс stage/ffmpeg/mp4_merge |
| `Output/Bench/results_latest.json` | последний замер |
| `/Volumes/K-DATA-2/AutoPilot/bench/work/staged/` | копии клипов с SD |
| `/Volumes/K-DATA-2/AutoPilot/bench/work/out/` | итоговые mp4 |
| `Output/Bench/results_*.json`, `LATEST.md`, `host_series/` | метрики |

```bash
# без Cursor: shell / двойной клик в Finder (убивает старый PID и поднимает новый)
./scripts/open_bench_web.sh
# или: open scripts/open_bench_web.command

# только страница: reuse если уже слушает / force restart
python3 scripts/bench_web.py --ensure --open
python3 scripts/bench_web.py --restart --open

# бенч + сервер + браузер
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --limit 5 --open
```

URL: http://127.0.0.1:8791/bench.html

Кнопка **«Перезапуск бенча»** на странице: останавливает текущий прогон (если есть), удаляет `staged/` и `out/` в cache work-dir, снова запускает тот же `run`/`camera`, что в последнем `bench_launch.json` (параметры пишутся при каждом старте бенча). CLI: `python3 scripts/bench_work.py --restart`.

Переключатель **«Первым после stage»** (`ffmpeg` / `mp4_merge`): какой merge идёт сразу после копирования с SD (второй — следом). Пишется в `bench_launch.json` → `--first`; на дашборде шаги прогресса тоже меняют порядок.

Кнопка **«SD перед каждым»**: перед *каждым* merge — полная копия с флешки (`--restage-each`), чтобы оба теста стартовали с одинаковыми входными условиями (тёплый page cache после stage). Без флага stage один раз, потом оба merge подряд.

Дашборд при `restage_each` показывает таймлайн **stage → тест → stage → тест** (подпись «SD перед ffmpeg» / «SD перед mp4_merge», поле `restage_for`). Процент полоски берётся из `state` инструмента (`pending` / `running` / `done`), а не из соседней фазы. Графики хоста в этом режиме — `stage_ffmpeg` и `stage_mp4_merge`; без флага — одна строка `stage`.

## Артефакты

| Путь | Что |
|---|---|
| `Input/Bench/bin/` | `mp4_merge` (скачивается скриптом) |
| `/Volumes/K-DATA-2/AutoPilot/bench/work/` | `staged/`, `out/` — медиа-корень; тесты: `AUTOPILOT_MEDIA_ROOT` |
| `Output/Bench/` | `results_*.json`, `LATEST.md`, `host_series/`, дашборд |

Смотреть тяжёлые артефакты:

```bash
open /Volumes/K-DATA-2/AutoPilot/bench/work
ls /Volumes/K-DATA-2/AutoPilot/bench/work/staged | head
ls /Volumes/K-DATA-2/AutoPilot/bench/work/out
```

## Что смотреть в результате

- `stage.MB_s` — потолок SD/ридера (не часть A/B).
- `ffmpeg.seconds` / `mp4_merge.seconds` и `MB_s` — чистый merge с SSD.
- `duration_sec` ≈ сумма исходников (оба должны совпасть с допуском).
- `winner_merge` + `speedup_mp4_merge_vs_ffmpeg`.
- `bench_total.elapsed_s` — суммарное **активное** время прогона (пауза не считается); `stage_s` / `ffmpeg_s` / `mp4_merge_s` по фазам.
- `host_load` в JSON / блок **Нагрузка хоста** на дашборде: по каждой фазе (stage / ffmpeg / mp4_merge) **avg · max · min** CPU, RAM, диск (SD read / SSD write на stage).
- Полные ряды и графики: `Output/Bench/host_series/` и `Output/Bench/host/*_latest.svg`.

## Ограничения

- Только одинаковые клипы одной камеры/настроек (как у 70mai Normal Front).
- `mp4_merge` принимает пути в argv — для очень длинных списков упрётесь в `ARG_MAX` (для ~100 OK).
- Итоговые mp4 по умолчанию **остаются** в медиа-корне `…/bench/work/out/`; убрать после замера: `--no-keep-outputs` или `python3 scripts/bench_work.py --clean-only`.
