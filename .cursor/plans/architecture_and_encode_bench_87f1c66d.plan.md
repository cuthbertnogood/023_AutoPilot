---
name: Architecture and encode bench
overview: "Корневой ARCHITECTURE.md описывает путь от устройств до Duo из готовых поездок. Кодек не выбирается заранее: отдельный bench сравнивает h264_videotoolbox и hevc_videotoolbox, решение — после замера."
todos: []
isProject: false
---

# Архитектура и bench кодека Duo

## Что фиксируем

Документ [`ARCHITECTURE.md`](ARCHITECTURE.md) в корне. Термины остаются в [`DESCRIPTION.md`](DESCRIPTION.md): клип → поездка → дуо, медиа-корень. Второго глоссария (`CONTEXT.md`) нет.

Уже решено и попадает в схему как есть:

- Duo собирается из **двух готовых поездок** (Front и Back), не из поминутных пар.
- Кадр: Front `scale` до 1920×1080, Back как есть, `vstack` → **1920×2160**.
- Короткая сторона добивается **чёрным кадром** до длины длинной. Звук — **только Front**; если Front короче, хвост без звука.
- **Normal** режется по разрыву `seq`. Все клипы **Event** одной камеры — одна поездка. Все клипы **Parking** одной камеры — одна поездка. Lapse пуст, Photo не видео — вне поездок.
- Parking (Front на карте 15 fps) не смешивается с Normal/Event (25 fps): свой Duo.
- Тяжёлые mp4 — только медиа-корень [`scripts/bench_work.py`](scripts/bench_work.py) `media_root()` → `/Volumes/K-DATA-2/AutoPilot`. Сейчас `MEDIA_WRITES_ENABLED = False`: прогон bench пишет mp4 только когда флаг включён и том смонтирован.

Кодек Duo **не выбирается в этом документе**. В схеме узел Encode подписан как результат bench: `h264_videotoolbox` или `hevc_videotoolbox`. Победителя вписываем после прогона, когда будут время и размер.

Имена файлов в доке (код Event/Parking/Duo ещё не пишет их; шаг 1 Normal уже пишет `trips/normal_<cam>_runN.mp4`):

- `trips/normal_{front|back}_run{N}.mp4`, `trips/event_{front|back}.mp4`, `trips/parking_{front|back}.mp4`
- `dual/normal_run{N}.mp4`, `dual/event.mp4`, `dual/parking.mp4`

## ARCHITECTURE.md

Один файл, по порядку:

1. Устройства: 70mai A810 (Front 3840×2160 HEVC 25 fps, Back 1920×1080 HEVC 25 fps, AAC), карта Samsung EVO Plus 256GB `/Volumes/NO NAME`, ридер Ugreen CM265, MacBook Air M3, Kingston XS2000 том K-DATA-2. Опора: [`README.md`](README.md), [`Input/Info/README.md`](Input/Info/README.md), [`Input/Ext Devices/README.md`](Input/Ext%20Devices/README.md).
2. Что с карты входит в процесс: `Normal`, `Event`, `Parking`. Не входят `.s_Front`, Photo, Lapse, GPS (GPS только рядом на карте).
3. Процесс: клипы с живого тома → поездка `-c copy` ([`scripts/concat_normal_run.py`](scripts/concat_normal_run.py) сегодня только Normal) → Duo. Event/Parking «целиком» и писатель Duo — целевой процесс, в коде их ещё нет; в доке это сказано прямо.
4. Схема сборки Duo из готовых поездок (mermaid):

```mermaid
flowchart TD
  tripF[TripFront]
  tripB[TripBack]
  scaleF[ScaleFront_1920x1080]
  pad[PadShorterBlack]
  stack[VStack_1920x2160]
  enc[Encode_benchWinner]
  dual[DualMp4]
  tripF --> scaleF --> pad
  tripB --> pad
  pad --> stack --> enc --> dual
```

Звук на схеме: дорожка Front в обход стека, в тот же mp4.

5. Ссылка на bench и на то, что выбор кодека открыт до замера.

В [`DESCRIPTION.md`](DESCRIPTION.md) поправить одно уточнение: разрыв `seq` = новая поездка **только для Normal**. Event и Parking — одна поездка на камеру на весь режим. Пример цепочки дополнить этими двумя поездками. Путь медиа-корня в DESCRIPTION не писать.

В [`README.md`](README.md) — одна строка-ссылка на `ARCHITECTURE.md`.

## Bench кодека

Отдельный скрипт [`scripts/bench_duo_encode.py`](scripts/bench_duo_encode.py), не смешивать с bench склейки без encode ([`scripts/bench_mp4_merge_vs_ffmpeg.py`](scripts/bench_mp4_merge_vs_ffmpeg.py)).

- Образец: одна пара Normal-клипов одного `seq` (Front+Back, ~60 с) с `/Volumes/NO NAME`. Тот же граф, что у Duo из поездок, только короткий. Чёрный pad на равных клипах не проявляется и для сравнения кодеков не нужен.
- Два прогона, один граф: `h264_videotoolbox` и `hevc_videotoolbox`. Звук Front копируется (`-c:a copy`), чтобы мерить видео.
- Метрики (время, размер, fps) — в репозиторий: `Output/Bench/duo_encode_bench.json`. Mp4 — `media_root()/bench/work/out/`. Если `MEDIA_WRITES_ENABLED` выключен или том не смонтирован, скрипт выходит с уже существующей ошибкой `media_root()` и json не подменяет выдуманными числами.
- Победителя скрипт не выбирает. После реального прогона решение вносится отдельно в `ARCHITECTURE.md`.
