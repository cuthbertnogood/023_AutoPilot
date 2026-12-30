---
name: Bench4 cache bottleneck
overview: "Диагностический bench4 на первой неопубликованной Normal-поездке (≥30 мин): максимум работы во внутреннем кэше, подробные логи encode, изолированные пробы и короткий SD-baseline, затем отчёт об узком месте без YouTube и без записи в реестр."
todos:
  - id: logging
    content: "Добавить логи encode/ffmpeg/stage/concat: speed, fps, realtime×, источник путей, хост-статы"
    status: completed
  - id: bench4-cli
    content: "CLI bench4: trip 4 после реестра, stage во внутренний кэш, пробы, encode/concat из кэша, skip YouTube/реестр"
    status: completed
  - id: dashboard
    content: "Веб-дашборд bench4 на время прогона: стадии, MB/s, realtime×, host stats"
    status: completed
  - id: clear-and-run
    content: Очистить старый bench/bench2 cache, дождаться SD, прогнать bench4 на поездке 4
    status: completed
  - id: report-publish
    content: Отчёт Output/Bench4/LATEST.md с узким местом; копия дуо и логов на Kingston; очистить кэш bench4; обновить BACKLOG/README
    status: completed
isProject: false
---

# Bench4: узкое место пайплайна и внутренний кэш

## Зачем

После [bench3](.cursor/plans/bench3_first_3_trips_03016ae8.plan.md) encode дуо идёт ~1.63× realtime, минутный [`scripts/bench_duo_encoder.py`](scripts/bench_duo_encoder.py) давал 3.90×. [BACKLOG.md](BACKLOG.md) требует логи и разбор, без слепой смены кодека.

Имя **bench4** в этом прогоне — диагностика пайплайна. План распознавания номеров [`.cursor/plans/bench4_plate_recognition_ce4dc766.plan.md`](.cursor/plans/bench4_plate_recognition_ce4dc766.plan.md) не трогаем.

## Что уже известно

- Карта `/Volumes/NO NAME` сейчас **не смонтирована**. Перед прогоном её нужно вставить.
- Реестр уже содержит поездки 1–3 (`bench3`, 132 клипа). Первая неопубликованная Normal-поездка — **trip 4**, **3038 с (~50.6 мин)**, 6 сегментов. Порог 30 мин закрывается одной поездкой.
- Боевой encode читает клипы с SD и пишет сегменты в `passes/<pass_id>/` на Kingston ([`scripts/autopilot/encode.py`](scripts/autopilot/encode.py), [`scripts/autopilot/runner.py`](scripts/autopilot/runner.py)). Внутренний кэш `~/Library/Caches/023_AutoPilot` сейчас только у bench/bench2 ([ADR 0009](docs/adr/0009-trip-merge-one-shot-staged.md), [ADR 0014](docs/adr/0014-media-root-from-paths-config.md)).
- ffmpeg в проде: `-loglevel error`, в `worker.log` только `encode done … in Ns`. `speed`/fps/drop не пишутся.
- Ориентиры прошлых бенчей: duo 3.90× с SD на минутной паре; bench2 — USB-перенос чанков; Kingston write после SLC ~41 MB/s, read ~907 MB/s; выход 8 Mbit/s ~1 MB/s.
- На Data ~40 GB свободно; старые `bench/` + `bench2/` в кэше ~31 GB. Клипы поездки 4 ~16 GB, дуо ~3 GB.

## Решения

- Профиль **fast**, `h264_videotoolbox`, `-allow_sw 0`. Кодек и битрейт не менять. Боевой проход на кэш не переключать.
- YouTube и реестр не трогать. Клипы поездки 4 остаются неопубликованными.
- Горячий путь bench4 — внутренний кэш: stage клипов, encode, concat, логи прогона.
- Короткий SD-baseline: изолированные чтения и encode первого сегмента с карты.
- Старый stage `bench/` и `bench2/` во внутреннем кэше удалить перед копированием. `icloud/`, репозиторий и Kingston не чистить этим шагом.
- Во время прогона — веб-дашборд. После отчёта: дуо и логи на Kingston, затем очистить кэш bench4.
- Happ VPN не останавливать.

```mermaid
flowchart TD
  Mount[SD_mounted] --> ClearOld[clear_old_bench_cache]
  ClearOld --> PlanTrip[plan_Normal_trip4]
  PlanTrip --> Stage[copy_trip4_to_internal_cache]
  Stage --> Probes[isolated_probes]
  Probes --> BaseSD[first_segment_encode_from_SD]
  BaseSD --> FullCache[full_trip4_encode_from_cache]
  FullCache --> Concat[concat_copy]
  Concat --> Report[LATEST_and_dashboard]
  Report --> Publish[copy_duo_logs_to_Kingston]
  Publish --> Wipe[clear_bench4_cache]
```

## Логирование

В [`scripts/autopilot/encode.py`](scripts/autopilot/encode.py) и runner:

- писать ffmpeg progress в лог сегмента: `out_time`, `fps`, `speed`, `drop_frames`/`dup_frames`, bitrate;
- на сегмент: wall, длительность видео, realtime×, число `-i`, размер выхода, источник путей (SD или cache), том записи;
- concat: wall и размер;
- stage: wall, байты, MB/s по каждому клипу и сумма;
- хост: CPU/диск через существующий [`scripts/bench_host_stats.py`](scripts/bench_host_stats.py).

Логи переживают прогон: сначала кэш/`Output/Bench4/`, после publish — Kingston `AutoPilot/bench4/`.

Для диагностики поднять `-loglevel` с `error` до уровня, где видны `speed` и предупреждения VT; stderr хранить целиком на сегмент, не только хвост ошибки.

## Пробы и прогон

Отдельный CLI, например `scripts/bench4_pipeline.py`, без upload/registry.

1. Проверить, что SD смонтирована; иначе стоп с явной ошибкой.
2. Очистить `~/Library/Caches/023_AutoPilot/bench` и `bench2`.
3. Собрать слоты Normal после фильтра реестра, взять первую оставшуюся поездку (`--max-trips` уже есть в [`scripts/autopilot/planner.py`](scripts/autopilot/planner.py)). Ожидание: trip 4, ~50.6 мин.
4. Stage Front+Back клипов этой поездки в `~/Library/Caches/023_AutoPilot/bench4/staged/`.
5. Пробы на тех же клипах:
   - sequential read SD vs cache;
   - decode Front 4K и Back 1080p без encode;
   - scale+vstack без VideoToolbox;
   - минутный дуо как старый bench, но с путями SD и cache;
   - полный первый сегмент ~10 мин с SD (запись baseline) и из кэша.
6. Полный encode всех сегментов поездки 4 **из кэша**, запись сегментов тоже во внутренний кэш `bench4/work/`.
7. Concat `-c copy` в дуо поездки 4.
8. Дашборд (порт свободный, не 8791–8794): стадии, MB/s stage, realtime× сегментов, host stats. Контракт status/html держать вместе, по образцу bench2.
9. Отчёт [`Output/Bench4/LATEST.md`](Output/Bench4/LATEST.md) + `results_latest.json`: таблица проб, сравнение с 3.90× и bench3 1.63×, названное узкое место, рекомендация для прода (менять или нет).
10. Скопировать дуо и логи на `/Volumes/kingston-cuthbert/AutoPilot/bench4/`, очистить внутренний кэш bench4.

Карта должна быть вставлена до шага 1. Оценка стены: stage ~16 GB + пробы + baseline сегмента + ~51 мин encode из кэша.

## Что не входит

- Распознавание номеров.
- Публикация YouTube и commit реестра.
- Смена кодека/битрейта и перевод боевого прохода на внутренний кэш.
- Event/Parking.
- Остановка Happ.

## Документы в конце задачи

Один проход: [`BACKLOG.md`](BACKLOG.md) (закрыть или обновить пункт encode), [`README.md`](README.md), при необходимости [`ARCHITECTURE.md`](ARCHITECTURE.md) — внутренний кэш как путь bench4, прод без изменений. Термины видео — [`DESCRIPTION.md`](DESCRIPTION.md): клип, поездка, сегмент дуо, stage.