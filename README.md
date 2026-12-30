# 023_AutoPilot

Обработка видео с microSD регистратора **70mai A810** (две камеры: Front + Back).

Термины: **клип → поездка → дуо → публикация** — см. [`DESCRIPTION.md`](DESCRIPTION.md). Два контекста (видео и iCloud): [`CONTEXT-MAP.md`](CONTEXT-MAP.md). Архитектура: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Цель

С каждого **прохода** карты: только ещё не опубликованные **клипы** → дуо (Front сверху, Back снизу) → до трёх **публикаций** на YouTube (Normal, Event, Parking). История клипов — в приватном **реестре**, не на флешке.

## Данные

| Что | Где |
|---|---|
| Источники (YAML) | [`data_sources.yaml`](data_sources.yaml) |
| Снимок текущей карты | [`Input/Info/`](Input/Info/) — README, inventory, meta, фото, [`sd_map.html`](Input/Info/sd_map.html) |
| Фото карты / ридера | [`Input/SD card/`](Input/SD%20card/) |
| Внешние устройства (связка) | [`Input/Ext Devices/`](Input/Ext%20Devices/) — MagSafe + Kingston XS2000 + Ugreen CM265 |
| Внешний SSD / **медиа-корень** | [`paths.json`](paths.json) `media.*` (сейчас `/Volumes/kingston-cuthbert/AutoPilot`); факты железа — [`Input/Ext SSD/`](Input/Ext%20SSD/) |
| Живой том карты | `/Volumes/NO NAME` (Samsung EVO Plus 256GB, FAT32) |

Структура на карте: `Normal` / `Event` / `Parking` / `Lapse` / `Photo` (пары Front+Back), плюс `GPSData*.txt` и маркер `.used.file.DR2810`.

## AutoPilot (YouTube)

Проход карты: реестр → манифест → съём с SD → сегменты дуо → upload → push реестра. Нужны `.venv` с зависимостями из `requirements-dev.txt` и OAuth в `~/.config/023_AutoPilot/`.

```bash
.venv/bin/python scripts/autopilot_cli.py check
.venv/bin/python scripts/autopilot_cli.py import-legacy      # один раз с карты (без --tolerant)
.venv/bin/python scripts/autopilot_cli.py plan --profile fast --privacy private --modes Normal --max-trips 1
.venv/bin/python scripts/autopilot_cli.py run                # worker в фоне; после съёма карту можно извлечь
.venv/bin/python scripts/autopilot_cli.py web --open         # :8794 — статус, съём, encode/upload
.venv/bin/python scripts/autopilot_cli.py selftest           # короткий private upload
```

Манифест и артефакты прохода: `{media_root}/passes/<pass_id>/` ([`paths.json`](paths.json)).

## Задачи (временные / bench)

1. **Импорт / склейка минут** — contiguous `Normal` клипы → один MP4 (`-c copy`).
2. **Dual-cam** — Front сверху + Back снизу (перекодирование, отдельно).

### Шаг 1 (быстрый): минуты → целый ролик

Временный инструмент. В целевой архитектуре поездка Normal определяется паузой больше 120 с ([ADR 0012](docs/adr/0012-normal-trip-by-time-gap.md)), а дуо собирается сегментами ([ADR 0013](docs/adr/0013-aligned-segmented-dual.md)).

Имена: `NOYYYYMMDD-HHMMSS-NNNNNNF.MP4` (seq в середине; F/B = камера).

1. Список `Normal/Front` или `Normal/Back`, сортировка по **seq**.
2. Разбить на **runs**: где `seq` идёт подряд (`n`, `n+1`, …). Разрыв = новая поездка / Event забрал номер.
3. Для выбранного run: concat demuxer + **`ffmpeg -c copy`** (без перекодирования; скорость ≈ чтение с карты ~120 MB/s).

```bash
# посмотреть пробеги
python3 scripts/concat_normal_run.py --list-only

# склеить Front-run → trips/ на медиа-томе (paths.json media.volume_mount)
python3 scripts/concat_normal_run.py --camera Front
python3 scripts/concat_normal_run.py --camera Front --run 1
python3 scripts/concat_normal_run.py --camera Front --run 1 --out /path/custom.mp4
```

На текущей карте: 462 Front → **8 runs** (самый длинный ~104 мин).

### Шаг / карта SD

Web-карта всей флешки (клипы → поездки, счётчики, размеры, оценка `-c copy`):

```bash
python3 scripts/sd_card_map.py          # → Input/Info/sd_map.html + .json
python3 scripts/sd_card_map.py --open   # сразу открыть в браузере
```

Стиль как filemap в `70mai_project` (квадраты-клипы, цвет = поездка). Пример: 104 клипа ≈ 1h44 → Front 26.5 GB + Back 6.6 GB = **33.1 GB** без перекодирования.

### Bench: mp4-merge vs ffmpeg

A/B склейки без encode: метод в [`Input/Bench/`](Input/Bench/), **артефакты и дашборд** в [`Output/Bench/`](Output/Bench/) (`work/out/` — итоговые mp4).

```bash
python3 scripts/bench_web.py --open                              # только UI
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1 --limit 5 --open
python3 scripts/bench_mp4_merge_vs_ffmpeg.py --run 1            # полный run
```

### Bench4: узкое место encode + внутренний кэш

Диагностика прохода дуо (первая неопубликованная Normal-поездка): stage на внутренний SSD, пробы, encode без YouTube. Итог: [`Output/Bench4/LATEST.md`](Output/Bench4/LATEST.md).

```bash
python3 scripts/bench4_web.py --restart --open    # :8795
python3 scripts/bench4_pipeline.py                # SD должна быть смонтирована
```

### Bench5: быстрый съём с SD (spill)

Сравнить, как быстрее освободить карту: copy на Data, copy на Kingston, spill-буфер, spill с потолком 4 GiB; затем encode дуо с Kingston. Без YouTube и реестра. Дашборд: инвентарь клипов, тома, перемещения. Итог: [`Output/Bench5/LATEST.md`](Output/Bench5/LATEST.md).

```bash
python3 scripts/bench5_web.py --restart --open    # :8796
python3 scripts/bench5_pipeline.py                # SD и Kingston должны быть смонтированы
```

## Agent rules

В [`.cursor/rules/`](.cursor/rules/) always-on:

- `token-economy` — целевые чтения, обрезка shell-output, без повторных дампов.
- `context-hygiene` — мелкие патчи, новый чат на новую тему.
- `project-plans-location` — планы в [`.cursor/plans/`](.cursor/plans/); хук выравнивает их с `~/.cursor/plans/` при правке и на границах сессии.

Конфигурация проекта (пути, хуки, правила, медиа-корень): [`docs/PROJECT_CONFIGURATION.md`](docs/PROJECT_CONFIGURATION.md).
