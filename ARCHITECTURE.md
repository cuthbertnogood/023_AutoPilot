# Архитектура 023_AutoPilot

Сквозной путь от железа до **дуо**: стек Front+Back в одном кадре. Термины — [`DESCRIPTION.md`](DESCRIPTION.md). Операции — [`README.md`](README.md).

## Устройства

| Компонент | Роль |
|---|---|
| **70mai A810** | Две камеры: **Front** (HEVC 3840×2160 @25 fps) и **Back** (HEVC 1920×1080 @25 fps). Parking Front @15 fps. Звук AAC ~64 kbps на клипах. |
| **microSD** | Samsung EVO Plus 256 GB, FAT32. Том **`/Volumes/NO NAME`**. |
| **Ugreen CM265** | USB-ридер карт, чтение с карты ~120 MB/s. |
| **Kingston XS2000** | Внешний SSD, медиа-корень **`/Volumes/K-DATA-2/AutoPilot`** (ExFAT). См. [`docs/adr/0001-media-root-on-k-data-2.md`](docs/adr/0001-media-root-on-k-data-2.md). |
| **MacBook Air M3** | Хост пайплайна и перекодирования Duo. Связка кабелей — [`Input/Ext Devices/README.md`](Input/Ext%20Devices/README.md). |

На карте: `Normal`, `Event`, `Parking`, `Lapse`, `Photo`, `GPSData*.txt`. Папка **`.s_Front`** — превью, в пайплайн **не** входит. Инвентарь — [`Input/Info/README.md`](Input/Info/README.md).

```mermaid
flowchart LR
  A810[70mai_A810]
  SD[(microSD_NO_NAME)]
  Reader[Ugreen_CM265]
  Mac[MacBook_Air_M3]
  XS2000[(K-DATA-2_AutoPilot)]
  Repo[Repo_Output_Bench]

  A810 --> SD
  SD --> Reader --> Mac
  Mac --> XS2000
  Mac --> Repo
```

## Иерархия данных

```
клип (1 мин, одна камера)  →  поездка (склейка −c copy)  →  дуо (Front↑ + Back↓, перекод)
```

Имена клипов: `^(NO|EV|PA|LA)YYYYMMDD-HHMMSS-<seq>(F|B).MP4$` (см. `scripts/concat_normal_run.py`).

### Правила поездки

| Режим на карте | Как режется поездка |
|---|---|
| **Normal** | По разрыву `seq` (несколько поездок; Event часто «съедает» номер). |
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
| **Normal** | Одно дуо из всех клипов режима, которых ещё нет в **реестре клипов**; таймлайн по возрастанию `seq`, стыки поездок — jump cut; **главы** в описании по исходным поездкам |
| **Event** | Одно дуо из неопубликованных Event-клипов |
| **Parking** | Одно дуо из неопубликованных Parking-клипов |

Если в режиме не осталось новых клипов — публикации этого режима нет. Следующий проход даёт **новые** видео на канале, не дописывает старые.

**Фильтр:** ключ клипа = **имя файла** на карте. В склейку только отсутствующие в реестре. **Пара камер:** минута участвует, если хотя бы одна сторона ещё не опубликована; вторая — чёрный кадр; в реестр после успеха — только реально взятые файлы.

**Реестр** ([`docs/adr/0010-clip-registry-private-github.md`](docs/adr/0010-clip-registry-private-github.md)): опубликованные клипы (имя, YouTube video id, время, режим, камера). Запись **только после** успешного upload (есть video id). Удаление видео с канала реестр не откатывает.

```mermaid
flowchart TB
  SD[live_SD_card]
  Ledger[clip_registry_private_git]
  SD --> Filter[unpublished_clips]
  Ledger --> Filter
  Filter --> DualN[dual_Normal]
  Filter --> DualE[dual_Event]
  Filter --> DualP[dual_Parking]
  DualN --> YT[YouTube_upload]
  DualE --> YT
  DualP --> YT
  YT --> Ledger
```

Целевые артефакты в медиа-корне `dual/` (писателей ещё нет): `dual/normal_pass.mp4`, `dual/event_pass.mp4`, `dual/parking_pass.mp4` — по одному файлу дуо на режим за проход, затем upload этого файла.

## Процесс

1. **Чтение** — клипы с живого тома карты (`--mount`), без обязательного копирования в `Input/`. `Input/` хранит документацию и карту SD, не сырьевой архив минут.
2. **Шаг 1 — поездка** — ffmpeg concat demuxer, **`-c copy`**, `+faststart`. Реализовано для **Normal**: `scripts/concat_normal_run.py`, карта `scripts/sd_card_map.py`.
3. **Шаг 2 — дуо** — из **двух готовых** mp4 поездок (Front + Back), не из поминутного стека. Перекод обязателен. **Скрипта шага 2 пока нет** — целевое поведение ниже.

```mermaid
flowchart TB
  subgraph card [SD_card]
    C1[clip_F]
    C2[clip_B]
  end
  subgraph step1 [Step1_trip_copy]
    T_F[trip_Front.mp4]
    T_B[trip_Back.mp4]
  end
  subgraph step2 [Step2_dual_encode]
    D[dual.mp4]
  end
  C1 --> T_F
  C2 --> T_B
  T_F --> D
  T_B --> D
```

### Медиа-корень (тяжёлые файлы)

Раскладка под `/Volumes/K-DATA-2/AutoPilot`:

| Каталог | Содержимое |
|---|---|
| `trips/` | Поездки шага 1 |
| `dual/` | Дуо шага 2 (зарезервировано) |
| `bench/work/staged/` | Копии клипов для bench склейки |
| `bench/work/out/` | Тяжёлые mp4 бенчей |

JSON, дашборд, метрики — в репозитории: `Output/Bench/`.

### Кэш перед iCloud

Файл с `/Volumes/K-DATA` или `/Volumes/K-DATA-2` на хосте проходит так:

| Стадия | Путь на хосте |
|---|---|
| Копируется | `/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/<хеш>.icloud-offload.partial` |
| На Mac (хеш сверен, ждёт облако) | `/Users/cuthbert/Library/Mobile Documents/com~apple~CloudDocs/BACKUP/K-DATA/…` и `…/BACKUP/K-DATA-2/…` |
| В облаке, копия ещё на Mac | тот же `BACKUP/…` |
| Локальная копия снята | тот же путь, файл без локальных данных |

Каталог репозитория временным хранилищем этих файлов не служит: ни `Input/`, ни `Output/`, ни корень проекта.

Это не медиа-корень. Поездки, дуо и bench по-прежнему на `/Volumes/K-DATA-2/AutoPilot` ([`docs/adr/0001-media-root-on-k-data-2.md`](docs/adr/0001-media-root-on-k-data-2.md)). Процедура выгрузки — [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md).

```mermaid
flowchart LR
  SSD[(K-DATA_и_K-DATA-2)]
  Cache[Library_Caches_023_AutoPilot_icloud]
  ICloud[iCloud_Drive_BACKUP]
  SSD --> Cache --> ICloud
```

## Что есть в коде сейчас

- **Normal, шаг 1:** `python3 scripts/concat_normal_run.py` → по умолчанию `trips/normal_<front|back>_run<N>.mp4` (N — индекс run, 0-based).
- **Карта SD:** `python3 scripts/sd_card_map.py` → `Input/Info/sd_map.html`.
- **Bench склейки (не дуо):** `scripts/bench_mp4_merge_vs_ffmpeg.py` — ffmpeg concat vs mp4-merge на run Front.
- **Bench2 (исследование tiered):** `scripts/bench2_tiered_merge.py` + дашборд `Output/Bench2/bench2.html` (:8792) — one-shot vs батчи; см. [`Input/Bench2/README.md`](Input/Bench2/README.md).

**Планируемые имена** (писателей ещё нет):

- `trips/event_<front|back>.mp4`, `trips/parking_<front|back>.mp4`
- `dual/normal_pass.mp4`, `dual/event_pass.mp4`, `dual/parking_pass.mp4` (за проход, см. целевой продукт выше)

## Сборка дуо из готовых поездок

Вход: `trip_front.mp4` + `trip_back.mp4` (один режим, один логический run / одна «цельная» поездка для Event/Parking).

1. **Видео Front:** `scale` до 1920×1080 (с сохранением пропорций, pad при необходимости), `setsar=1`.
2. **Видео Back:** привести к 1920×1080 тем же способом (Back уже 1080p по ширине).
3. **Разная длина:** короткий поток добить **чёрным кадром** (`tpad` / `tpad`+`color`) до длительности длинного.
4. **`vstack`** → кадр **1920×2160** (Front сверху, Back снизу).
5. **Звук:** только дорожка **Front**. Если Front короче видео после pad — на хвосте тишина.

```mermaid
flowchart TB
  IN_F[trip_Front]
  IN_B[trip_Back]
  S_F[scale_1920x1080]
  S_B[scale_1920x1080]
  P_F[pad_black_if_shorter]
  P_B[pad_black_if_shorter]
  VS[vstack]
  A[audio_Front_only]
  ENC[videotoolbox_encode]
  OUT[dual.mp4]

  IN_F --> S_F --> P_F --> VS
  IN_B --> S_B --> P_B --> VS
  IN_F --> A
  VS --> ENC --> OUT
  A --> OUT
```

Пара Front/Back для одного дуо: по индексу run в `sd_card_map.pair_trips()` (для Normal); для Event/Parking — одна пара файлов на режим.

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
| `concat_normal_run.py` | Шаг 1, Normal only |
| `sd_card_map.py` | Визуализация клип→поездка |
| `bench_mp4_merge_vs_ffmpeg.py` | Скорость склейки без encode |
| `bench_duo_encoder.py` | A/B кодеков для графа дуо (одна минутная пара) |