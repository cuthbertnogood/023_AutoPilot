---
name: Duo architecture bench
overview: Корневой ARCHITECTURE.md от устройств до Duo из готовых поездок, правка глоссария под правила Event/Parking, и отдельный bench скорости h264_videotoolbox против hevc_videotoolbox без выбора победителя.
todos:
  - id: architecture-md
    content: "Написать ARCHITECTURE.md: устройства, процесс, схема сборки Duo, слот кодека без победителя; ссылка из README"
    status: completed
  - id: glossary-adr
    content: Уточнить поездку в DESCRIPTION.md и добавить ADR 0002 (Event и Parking — одна поездка на камеру)
    status: completed
  - id: encoder-bench
    content: "Скрипт bench_duo_encoder.py: минутная пара, vstack 1920×2160, 8 Мбит/с, h264 vs hevc VideoToolbox, JSON в Output/Bench"
    status: completed
  - id: encoder-run
    content: Прогнать bench через media_root(); при отказе флага не включать. Если есть цифры — дописать в ARCHITECTURE.md без выбора победителя
    status: completed
isProject: false
---

# Архитектура и bench кодека Duo

Документ и замер. Сборщик Duo и смена нарезки Event/Parking в коде не входят в эту работу: [`scripts/concat_normal_run.py`](scripts/concat_normal_run.py) и [`scripts/sd_card_map.py`](scripts/sd_card_map.py) по-прежнему режут любой режим по разрыву `seq` и только `Normal`.

## Решения, уже зафиксированные

- Duo собирается из двух готовых поездок (Front и Back), не из поминутного стека клипов.
- Кадр: Front `scale` до 1920×1080, Back как есть, `vstack` → **1920×2160**.
- Короткая сторона добивается чёрным кадром до длинной. Звук только Front; если Front короче, хвост без звука.
- Поездки: **Normal** — по разрыву `seq`. **Event** одной камеры — одна поездка. **Parking** одной камеры — одна поездка. Lapse пуст, Photo не видео. Режимы не смешиваются. Parking Duo на своих 15 fps.
- Кодек не выбираем. Кандидаты: `h264_videotoolbox` и `hevc_videotoolbox`.

Тяжёлые файлы — медиа-корень `/Volumes/K-DATA-2/AutoPilot` ([`docs/adr/0001-media-root-on-k-data-2.md`](docs/adr/0001-media-root-on-k-data-2.md)): `trips/`, зарезервированный `dual/`. Сейчас `MEDIA_WRITES_ENABLED = False` в [`scripts/bench_work.py`](scripts/bench_work.py). Скрипт bench вызывает `media_root()` и при выключенной записи выходит с уже существующей ошибкой. Флаг в этой работе не переключать.

## ARCHITECTURE.md

Новый файл в корне. Кратко, со ссылками на [`DESCRIPTION.md`](DESCRIPTION.md), [`README.md`](README.md), [`Input/Info/README.md`](Input/Info/README.md), [`Input/Ext Devices/README.md`](Input/Ext%20Devices/README.md).

Устройства: 70mai A810 (Front HEVC 3840×2160@25, Back HEVC 1920×1080@25, Parking Front 15 fps), карта Samsung в `/Volumes/NO NAME` через Ugreen CM265, Kingston XS2000 как медиа-корень, MacBook Air M3. Превью `.s_Front` в пайплайн не входит.

Две схемы mermaid:

1. Устройства → карта → клип → поездка (`-c copy`) → Duo.
2. Сборка Duo из двух mp4 поездок: scale Front, чёрный pad короткой стороны, `vstack`, звук Front, энкодер VideoToolbox (слот без победителя).

Отдельно два абзаца: что уже делает код (Normal, `trips/normal_<cam>_runN.mp4`) и целевые имена, которых писателя ещё нет: `trips/event_<cam>.mp4`, `trips/parking_<cam>.mp4`, `dual/normal_runN.mp4`, `dual/event.mp4`, `dual/parking.mp4`.

В [`README.md`](README.md) одна ссылка на этот файл.

## Глоссарий и ADR

В [`DESCRIPTION.md`](DESCRIPTION.md) уточнить термин **поездка**: разрыв `seq` режет только Normal; Event и Parking — по одной поездке на камеру. Разрешение кадра, кодек и чёрный кадр в глоссарий не класть.

ADR [`docs/adr/0002-event-and-parking-are-one-trip.md`](docs/adr/0002-event-and-parking-are-one-trip.md): почему Event и Parking не режутся по `seq`, хотя Normal режется. Отдельный `CONTEXT.md` не заводить — словарь проекта уже в `DESCRIPTION.md`.

## Bench кодека

Новый CLI [`scripts/bench_duo_encoder.py`](scripts/bench_duo_encoder.py), не встраивать в дашборд склейки.

- Вход: одна пара Normal-клипов с одним `seq` (Front+Back) с `--mount`, либо явные `--front` и `--back`. Минуты достаточно: граф тот же, что у короткой поездки.
- Граф: Front → 1920×1080, Back → 1920×1080 (`setsar=1`), `vstack`, `-map` звука Front. Pad в этом замере не нужен — клипы одной минуты одной длины.
- Два прогона подряд, один и тот же средний видеобитрейт **8 Мбит/с**, `-allow_sw 0`, чтобы софт-fallback не исказил время: `h264_videotoolbox`, затем `hevc_videotoolbox`.
- MP4 только через `media_root()/bench/work/out/` (`duo_h264.mp4`, `duo_hevc.mp4`). В репозиторий — JSON [`Output/Bench/duo_encoder.json`](Output/Bench/duo_encoder.json): `elapsed_s`, размер, битрейт, realtime factor (длительность клипа / время сборки).
- Победителя скрипт не назначает. Если прогон прошёл, те же две строки цифр дописать в `ARCHITECTURE.md` в слот кодека, без выбора. Если `media_root()` отказал из-за флага — остановиться и сообщить, флаг не включать.
