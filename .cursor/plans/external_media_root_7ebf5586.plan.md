---
name: External media root
overview: Тяжёлые медиа (stage, trip, bench out) пишутся только в `/Volumes/K-DATA-2/AutoPilot`. Если том не смонтирован — ошибка, без fallback на внутренний SSD. Характеристики диска и раскладка — в документации.
todos:
  - id: media-root-helper
    content: media_root() + default_work_dir() на K-DATA-2; жёсткий fail без is_mount; убрать AUTOPILOT_CACHE_DIR
    status: completed
  - id: wire-outputs
    content: Дефолт concat → trips/; бенч staged/out → bench/work; подписи путей в скриптах
    status: completed
  - id: docs
    content: Input/Ext SSD/README, data_sources.yaml, README, Bench README, термин в DESCRIPTION, ADR 0001
    status: completed
isProject: false
---

# Медиа-корень на K-DATA-2

## Решение

**Медиа-корень** — каталог тяжёлых файлов вне репозитория: `/Volumes/K-DATA-2/AutoPilot` на томе **K-DATA-2** (Kingston XS2000, ExFAT). Метрики и UI остаются в [`Output/Bench/`](Output/Bench/).

Если `/Volumes/K-DATA-2` не смонтирован — выход с явной ошибкой. Не создавать каталог в `/Volumes/` на внутреннем диске (иначе он затенит точку монтирования). Не откатываться на `~/Library/Caches`. Явный `AUTOPILOT_MEDIA_ROOT` — только для тестов: путь должен уже существовать, иначе та же ошибка. Старый `AUTOPILOT_CACHE_DIR` убираем, чтобы не было двух домов.

Раскладка:

- `bench/work/staged/` — копии клипов с SD
- `bench/work/out/` — mp4 бенча
- `trips/` — поездки шага 1 (`concat_normal_run`)
- `dual/` — зарезервирован под дуо; писателя ещё нет, только в доке

Существующий кэш в `~/Library/Caches/023_AutoPilot` не переносим.

Проверка монтирования до любого `mkdir`: `Path("/Volumes/K-DATA-2").is_mount()`.

## Диск (факты, без драйвера)

Снято с машины, не из паспорта:

- Диск `disk5`, Kingston **XS2000**, USB, GUID. Том **K-DATA-2** = `disk5s2`, ExFAT, ~256 GB, свободно **~127 GiB** (~53%). Каталог `AutoPilot` пустой. Соседний том **K-DATA** не используем.
- `Device Speed` = 4 (SuperSpeed+, **10 Гбит/с**). Отдельный драйвер Kingston не ставим: macOS сам везёт USB и ExFAT.
- XS2000 заявлен как USB 3.2 Gen 2×2 (20 Гбит/с); этот Mac договорился на 10 Гбит/с. Потолок линка ~1 ГБ/с, не «2000 MB/s». Для склейки этого хватает: узкое место чтения — ридер карты ~120 MB/s ([`data_sources.yaml`](data_sources.yaml)).
- ExFAT: кластер 128 КБ, `noowners`, `noatime`. Не опираться на unix-права, симлинки и APFS clone. `+faststart` может кратко требовать ~2× места.

Внутренний Data volume тоже ~112 GiB свободно — внешний диск нужен, чтобы не забивать системный SSD и не тащить mp4 в git, а не потому что внутри кончилось место.

## Код

Один хелпер (в [`scripts/bench_work.py`](scripts/bench_work.py), его уже импортируют бенч-скрипты):

- `media_root()` — проверка `is_mount` или `AUTOPILOT_MEDIA_ROOT`
- `default_work_dir()` → `media_root() / "bench" / "work"` вместо `~/Library/Caches/023_AutoPilot/bench/work`

[`scripts/concat_normal_run.py`](scripts/concat_normal_run.py): дефолт `--out` сейчас `Output/normal_<cam>_runN.mp4` (стр. ~161) → `media_root() / "trips" / ...`. Явный `--out` не трогаем.

Комментарии в [`scripts/bench_mp4_merge_vs_ffmpeg.py`](scripts/bench_mp4_merge_vs_ffmpeg.py) и строки дашборда, где зашит путь кэша, обновить на медиа-корень.

## Документация

- Новый [`Input/Ext SSD/README.md`](Input/Ext%20SSD/README.md): модель, разделы, ExFAT, свободное место, линк 10 Гбит/с, «драйвер не нужен», фото [`IMG_3204.heic`](Input/Ext%20SSD/IMG_3204.heic), раскладка каталогов, правило «нет тома — ошибка».
- [`data_sources.yaml`](data_sources.yaml): источник `ext_ssd_xs2000` по образцу карты SD.
- [`README.md`](README.md): строка в таблице «Данные» и дефолтный путь поездки.
- [`Input/Bench/README.md`](Input/Bench/README.md): `staged/` и `out/` на медиа-корне; `Output/Bench/` остаётся в репо.
- [`DESCRIPTION.md`](DESCRIPTION.md): один термин **медиа-корень** (тяжёлые файлы вне репо). Конкретный путь туда не класть — он в README.
- ADR [`docs/adr/0001-media-root-on-k-data-2.md`](docs/adr/0001-media-root-on-k-data-2.md): почему внешний ExFAT, а не внутренний APFS (место на системном диске vs скорость/права ExFAT; отказ от тихого fallback).
