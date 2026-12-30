# Архитектура 023_AutoPilot

Сквозной путь от железа до **дуо**: стек Front+Back в одном кадре. Термины — [`DESCRIPTION.md`](DESCRIPTION.md). Операции — [`README.md`](README.md).

## Устройства

| Компонент | Роль |
|---|---|
| **70mai A810** | Две камеры: **Front** (HEVC 3840×2160 @25 fps) и **Back** (HEVC 1920×1080 @25 fps). Parking Front @15 fps. Звук AAC ~64 kbps на клипах. |
| **microSD** | Samsung EVO Plus 256 GB, FAT32. Том **`/Volumes/NO NAME`**. |
| **Ugreen CM265** | USB-ридер карт, чтение с карты ~120 MB/s. |
| **Внешний SSD** | Медиа-корень **`media.volume_mount`/`root_subdir`** из [`paths.json`](paths.json) (сейчас **`/Volumes/kingston-cuthbert/AutoPilot`**). См. [`docs/adr/0014-media-root-from-paths-config.md`](docs/adr/0014-media-root-from-paths-config.md). Тома **K-DATA**/**K-DATA-2** — только iCloud BACKUP. |
| **MacBook Air M3** | Хост пайплайна и перекодирования Duo. Связка кабелей — [`Input/Ext Devices/README.md`](Input/Ext%20Devices/README.md). |

На карте: `Normal`, `Event`, `Parking`, `Lapse`, `Photo`, `GPSData*.txt`. Папка **`.s_Front`** — превью, в пайплайн **не** входит. Инвентарь — [`Input/Info/README.md`](Input/Info/README.md).

```mermaid
flowchart LR
  A810[70mai_A810]
  SD[(microSD_NO_NAME)]
  Reader[Ugreen_CM265]
  Mac[MacBook_Air_M3]
  MediaSSD[(media_root_paths_json)]
  Repo[Repo_Output_Bench]

  A810 --> SD
  SD --> Reader --> Mac
  Mac --> MediaSSD
  Mac --> Repo
```

## Иерархия данных

```
клип → поездка (логика режима) → сегмент дуо (encode, общий таймлайн) → публикация (concat −c copy + YouTube)
```

Имена клипов: `^(NO|EV|PA|LA)YYYYMMDD-HHMMSS-<seq>(F|B).MP4$` (см. `scripts/concat_normal_run.py`).

### Правила поездки

| Режим на карте | Как режется поездка |
|---|---|
| **Normal** | Пауза **>120 с** между концом клипа и началом следующего ([`docs/adr/0012-normal-trip-by-time-gap.md`](docs/adr/0012-normal-trip-by-time-gap.md)). Разрыв `seq` из‑за Event поездку **не** режет. |
| **Event** | Все клипы **одной** камеры → **одна** поездка. |
| **Parking** | Все клипы **одной** камеры → **одна** поездка. |
| **Lapse** | На карте пусто; в пайплайн не входит. |
| **Photo** | Не видео; в поездки не входит. |

Режимы **не смешиваются**: Duo для Parking собирается из parking-поездок (15 fps), отдельно от Normal/Event.

Обоснование для Event/Parking — [`docs/adr/0002-event-and-parking-are-one-trip.md`](docs/adr/0002-event-and-parking-are-one-trip.md).

## Целевой продукт (YouTube)

Один **проход** смонтированной карты → до **трёх публикаций** ([`docs/adr/0011-youtube-three-publications-per-pass.md`](docs/adr/0011-youtube-three-publications-per-pass.md)):

| Режим | Что в публикации |
|---|---|
| **Normal** | Одно дуо из всех клипов режима, которых ещё нет в **реестре клипов**; хронологический таймлайн, стыки поездок — jump cut; **главы** в описании по исходным поездкам |
| **Event** | Одно дуо из неопубликованных Event-клипов |
| **Parking** | Одно дуо из неопубликованных Parking-клипов |

Если в режиме не осталось новых клипов — публикации этого режима нет. Следующий проход даёт **новые** видео на канале, не дописывает старые.

**Фильтр:** ключ клипа = **имя файла** на карте. В склейку только отсутствующие в реестре. **Пара камер:** минута участвует, если хотя бы одна сторона ещё не опубликована; вторая — чёрный кадр; в реестр после успеха — только реально взятые файлы.

**Реестр** ([`docs/adr/0010-clip-registry-private-github.md`](docs/adr/0010-clip-registry-private-github.md)): опубликованные клипы (имя, YouTube video id, время, режим, камера). Запись **только после** успешного upload (есть video id). Удаление видео с канала реестр не откатывает.

**Главы и лимиты** ([`0011`](docs/adr/0011-youtube-three-publications-per-pass.md)): главы с `0:00`, отрезок короче 10 с присоединяется к соседнему, при менее чем трёх главах разметка не добавляется. Подпись главы — начало, конец и длительность поездки; во времени точки, не двоеточия. В описании — ссылка на карту публикаций в приватном реестре. Режим длиннее 12 ч делится на несколько публикаций по границе поездки. Нужны подтверждённый аккаунт YouTube и замеренный сетевой путь; Happ VPN скрипты не переключают.

```mermaid
flowchart TB
  Pull[registry_pull]
  Plan[pass_manifest]
  SD[live_SD_card]
  Harvest[spill_Data_drain_Kingston]
  Seg[encode_aligned_segments]
  Join[concat_copy_per_mode]
  Up[resumable_upload]
  Reg[registry_commit_push]
  Clean[cleanup_pass_files]
  Pull --> Plan
  SD --> Plan
  Plan --> Harvest
  Harvest --> Seg --> Join --> Up --> Reg --> Clean
```

Артефакты прохода: `{media_root}/passes/<pass_id>/` — манифест, `segments/`, финалы `normal_pass.mp4` / `event_pass.mp4` / `parking_pass.mp4` (писателей нет). После успешного push реестра каталог прохода удаляется.

## Процесс (целевой проход YouTube)

1. **`git pull`** в клоне реестра ([`0010`](docs/adr/0010-clip-registry-private-github.md)); при недоступности — стоп.
2. **План** — манифест прохода: неопубликованные клипы, поездки, длительности, главы, профиль **fast**/**quality**; проверка свободного места на медиа-томе и резерва Data для съёма.
3. **Съём** — клипы плана SD → spill на Data, drain на Kingston; карта свободна после копирования с SD ([`0015`](docs/adr/0015-sd-harvest-before-encode.md)).
4. **Сегменты** — encode дуо с harvested-путей ([`0013`](docs/adr/0013-aligned-segmented-dual.md)); битые клипы в отчёт, не в реестр.
5. **Финал режима** — concat сегментов **`-c copy`** → `*_pass.mp4`; сверка длительности через ffprobe с манифестом.
6. **Upload** — resumable; metadata с `pass_id` и режимом; OAuth на хосте; privacy **private** по умолчанию ([`0011`](docs/adr/0011-youtube-three-publications-per-pass.md)).
7. **Реестр** — commit + push имён с video id; затем удаление `passes/<pass_id>/`.

Импорт legacy из `/.70mai/` на карте — один раз до первого прохода ([`0010`](docs/adr/0010-clip-registry-private-github.md)).

### Медиа-корень (тяжёлые файлы)

Канон: [`paths.json`](paths.json) + [`docs/adr/0014-media-root-from-paths-config.md`](docs/adr/0014-media-root-from-paths-config.md).

| Каталог | Содержимое |
|---|---|
| `passes/<pass_id>/` | Манифест, сегменты, финалы прохода (временно) |
| `trips/` | **Временный** CLI `concat_normal_run.py`, не целевой контур YouTube |
| `bench/work/…`, `bench2/work/…` | Артефакты бенчей на медиа-томе |
| `~/Library/Caches/023_AutoPilot/…` | Stage бенчей ([`0009`](docs/adr/0009-trip-merge-one-shot-staged.md)); spill съёма прохода `autopilot/<pass_id>/spill/` ([`0015`](docs/adr/0015-sd-harvest-before-encode.md)) |

JSON, дашборд, метрики — в репозитории: `Output/Bench/`, `Output/Bench2/`.

### Кэш перед iCloud

Файл с `/Volumes/K-DATA` или `/Volumes/K-DATA-2` на хосте проходит так:

| Стадия | Путь на хосте |
|---|---|
| Копируется | `/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/<хеш>.icloud-offload.partial` |
| На Mac (хеш сверен, ждёт облако) | `/Users/cuthbert/Library/Mobile Documents/com~apple~CloudDocs/BACKUP/K-DATA/…` и `…/BACKUP/K-DATA-2/…` |
| В облаке, копия ещё на Mac | тот же `BACKUP/…` |
| Локальная копия снята | тот же путь, файл без локальных данных |

Каталог репозитория временным хранилищем этих файлов не служит: ни `Input/`, ни `Output/`, ни корень проекта.

Это не медиа-корень видео-прохода. Процедура выгрузки — [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md).

```mermaid
flowchart LR
  SSD[(K-DATA_и_K-DATA-2)]
  Cache[Library_Caches_023_AutoPilot_icloud]
  ICloud[iCloud_Drive_BACKUP]
  SSD --> Cache --> ICloud
```

## Что есть в коде сейчас (временные инструменты)

- **Normal concat по `seq`:** `scripts/concat_normal_run.py` → `trips/normal_<cam>_run<N>.mp4` — **не** границы поездок прод ([`0012`](docs/adr/0012-normal-trip-by-time-gap.md)).
- **Карта SD:** `scripts/sd_card_map.py` — runs по `seq` для визуализации.
- **Bench / Bench2:** склейка и tiered vs one-shot; прод-выбор one-shot для staged бенча ([`0009`](docs/adr/0009-trip-merge-one-shot-staged.md)).

**AutoPilot (проход YouTube):** [`scripts/autopilot_cli.py`](scripts/autopilot_cli.py), пакет [`scripts/autopilot/`](scripts/autopilot/), панель `http://127.0.0.1:8794/autopilot.html`. Реестр — клон из [`paths.json`](paths.json) `autopilot.registry_clone`. Импорт `/.70mai/` — `import-legacy`.

## Сборка дуо (целевая, по сегментам)

Общий таймлайн пар клипов; отсутствующая сторона — чёрный кадр; звук только Front ([`0013`](docs/adr/0013-aligned-segmented-dual.md)). На **один сегмент** (одна поездка Normal или кусок Event/Parking):

1. **Front / Back:** `scale` → 1920×1080, `setsar=1`; fps режима (Parking Front @15).
2. Слоты выровнены по max длительности; pad чёрным / тишина.
3. **`vstack`** → **1920×2160**; encode **VideoToolbox** (профиль ниже).
4. Сегменты режима → concat **`-c copy`** в `*_pass.mp4`.

```mermaid
flowchart TB
  Clips[paired_clips_on_SD]
  Slot[aligned_slots]
  Seg[segment_encode]
  Final[concat_copy_pass]

  Clips --> Slot --> Seg --> Final
```

### Кодек и битрейт дуо

**Прод (публикация на YouTube):** два **профиля битрейта** на шаге encode дуо (отдельного «сжать перед upload» нет — YouTube перекодирует снова). Выбор — один раз за проход, до сборки дуо; загружается готовый файл.

| Профиль | Видеобитрейт | Когда |
|---|---|---|
| **fast** | **8 Mbit/s** | приоритет время upload / меньший файл (~×2 быстрее к **quality** по объёму) |
| **quality** (по умолчанию) | **16 Mbit/s** | рекомендация YouTube для 1440p @25 fps; кадр дуо 1920×2160 ближе к 1440p, чем к 4K |

Справка: [YouTube recommended upload encoding settings](https://support.google.com/youtube/answer/1722171).

Кодек на M3: **`h264_videotoolbox`** или **`hevc_videotoolbox`** (выбор после bench), `-allow_sw 0`.

**Bench** (`bench_duo_encoder.py`, 8 Mbit/s на минутную пару — замер скорости кодеков, совпадает с профилем **fast**):

| Кодек | elapsed_s | realtime× | размер MB | примечание |
|---|---:|---:|---:|---|
| h264_videotoolbox | 15.38 | 3.90 | 58.37 | одна минутная пара Normal, 8 Mbit/s |
| hevc_videotoolbox | 17.17 | 3.50 | 58.60 | тот же вход |

Источник: [`Output/Bench/duo_encoder.json`](Output/Bench/duo_encoder.json). Победитель кодека **не** зафиксирован. Битрейт прод — **fast** (8) или **quality** (16), дефолт **quality**.

## Связанные инструменты

| Инструмент | Назначение |
|---|---|
| `concat_normal_run.py` | Временная склейка Normal по `seq` |
| `sd_card_map.py` | Визуализация клип→поездка |
| `bench_mp4_merge_vs_ffmpeg.py` | Скорость склейки без encode |
| `bench_duo_encoder.py` | A/B кодеков для графа дуо (одна минутная пара) |