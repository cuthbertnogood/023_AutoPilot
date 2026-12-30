---
name: Bench5 spill harvest
overview: "Bench5 на следующей неопубликованной Normal-поездке (ожидается trip 4, ~51 мин): сравнить способы быстро снять клипы с SD, чтобы карту можно было вернуть в регистратор, затем encode с Kingston без YouTube и без записи в реестр."
todos:
  - id: logging
    content: "Логи harvest/spill/encode: per-file MB/s, паузы буфера, drain lag, iostat SD/Data/Kingston, ffmpeg speed; по ним назвать узкое место"
    status: completed
  - id: bench5-cli
    content: "CLI bench5: план trip 4, harvest A–D (Data / Kingston / spill / spill 4GiB), зонды SD и Kingston, encode+concat с Kingston, без YouTube/реестра"
    status: completed
  - id: dashboard
    content: "Детальный дашборд :8796: инвентарь клипов, размеры, пути хранения, перемещения SD→буфер→Kingston→сегменты→дуо; UI sync с status.json"
    status: completed
  - id: run-bench5
    content: Прогнать bench5 на trip 4 при смонтированных SD и Kingston, резерв Data 25 GiB
    status: cancelled
  - id: report-docs
    content: LATEST.md с рекомендацией для прода; копия на Kingston; очистить кэш bench5; обновить README и BACKLOG
    status: completed
isProject: false
---

# Bench5: быстрый съём с SD через spill-буфер

## Зачем

Цель прохода: **как можно раньше освободить флешку**. Encode и YouTube могут идти позже.

Сейчас прод читает клипы прямо с SD на всё время encode ([`scripts/autopilot/runner.py`](scripts/autopilot/runner.py) `input_source="sd"`). Bench4 показал: stage ~16 GB за 137 с (~114 MB/s), encode из кэша ~3.82×. Полный stage оригиналов на Data невозможен: неопубликованных клипов ~160 GiB, на Data ~98 GiB свободно. Выбранный путь: **внутренний диск только как временный буфер**, фоновый слив на Kingston, карта свободна когда все нужные клипы ушли с SD.

Bench5 **не** переводит боевой CLI на этот путь и **не** снимает всю карту. Объём как у bench4: первая неопубликованная Normal-поездка (`max_trips=1`). Сейчас это снова **trip 4**, ~3060 с, 6 сегментов.

## Что уже известно

- SD `/Volumes/NO NAME` смонтирована; Kingston `/Volumes/kingston-cuthbert` смонтирован (~400 GiB свободно).
- Чтение SD через Ugreen CM265 ~115–126 MB/s. Запись Kingston после SLC ~41 MB/s; чтение Kingston ~907 MB/s.
- Прямой copy SD→Kingston на большой объём упрётся в запись XS2000. Spill нужен, чтобы чтение SD шло близко к 114 MB/s, пока буфер на Data не упрётся в резерв.
- На одной поездке ~16 GB буфер **не заполнится**. Чтобы проверить паузу/догон, отдельный прогон с искусственным потолком буфера (например 4 GiB).
- Кодек не менять: `h264_videotoolbox`, профиль **fast**, `-allow_sw 0`. Happ не останавливать.
- YouTube и реестр не трогать. Клипы trip 4 остаются неопубликованными.

## Алгоритм harvest (то, что меряем)

```mermaid
flowchart LR
  SD[SD_card]
  Buf[Data_spill_buffer]
  King[Kingston_originals]
  Enc[Encode_duo]
  YT[YouTube_later]
  SD -->|"max_read"| Buf
  Buf -->|"drain_async"| King
  King --> Enc
  Enc --> YT
```

1. Копировать клипы SD → `~/Library/Caches/023_AutoPilot/bench5/spill/` крупными блоками.
2. Второй поток сразу переносит готовые файлы на Kingston `AutoPilot/bench5/originals/` и удаляет их из буфера.
3. Если буфер упирается в потолок или на Data остаётся меньше резерва (**25 GiB**), чтение SD ждёт drain.
4. **Карта свободна**, когда копирование с SD закончено, даже если drain на Kingston ещё идёт.
5. Encode сегментов дуо **с Kingston**, запись сегментов/дуо тоже на Kingston. После проверки дуо оригиналы harvest можно удалить.

Главная метрика: **wall до «можно вынуть карту»**. Вторая: средняя MB/s чтения SD. Третья: encode realtime× с Kingston vs bench4 3.82×.

Узкое место нельзя назвать по одной средней скорости. В логах должно быть видно, **кто ждал кого**: SD, буфер Data, запись Kingston, или encode.

## Сравнение на одной поездке

Одни и те же Front+Back клипы trip 4, четыре harvest-прогона (карта читается несколько раз — это нормально для bench):

- **A. SD → Data** — baseline bench4, карта свободна после copy на внутренний диск.
- **B. SD → Kingston напрямую** — без буфера; ожидаем просадку к скорости записи XS2000.
- **C. Spill без искусственного потолка** — trip целиком влезает в свободные ~98 GiB; time-to-eject должен быть близок к A, drain может закончиться позже.
- **D. Spill с потолком буфера 4 GiB** — принудительная пауза SD и догон drain; проверка логики, которая понадобится на полной карте.

Короткий зонд до harvest: sequential read одного Front-клипа с SD; sequential write ~1 GiB на Kingston.

После D (или после C, если D сохранил полный набор на Kingston): полный encode trip 4 с Kingston, concat `-c copy`, без upload.

Оценка стены: зонды + 4× copy ~16 GB + encode ~15–20 мин. Порядок часа, не полный съём 160 GiB.

## Реализация

Новые файлы по образцу bench4, прод не менять:

- [`scripts/bench5_work.py`](scripts/bench5_work.py) — пути, `status.json`, порт **8796**
- [`scripts/bench5_pipeline.py`](scripts/bench5_pipeline.py) — план trip, harvest A–D, encode/concat, отчёт
- [`scripts/bench5_web.py`](scripts/bench5_web.py) + [`Output/Bench5/bench5.html`](Output/Bench5/bench5.html) — детальный дашборд от исходных клипов до дуо (см. раздел ниже)
- Правило UI sync для bench5, как [`bench2-ui-sync.mdc`](.cursor/rules/bench2-ui-sync.mdc)
- Кэш: `~/Library/Caches/023_AutoPilot/bench5/`; публикация логов/дуо: `{media}/bench5/`

Копирование: не один `shutil.copy2` без учёта буфера; считать байты/MB/s по файлу и сумме. Перед стартом проверить SD, Kingston, резерв 25 GiB на Data. Старый bench4 cache не раздувать; bench5 cache очистить до/после.

## Логирование узких мест

Писать так, чтобы после прогона по [`Output/Bench5/bench5_run.log`](Output/Bench5/bench5_run.log), `results_latest.json` и дашборду было видно bottleneck каждой фазы. Образец encode-логов — bench4 ([`scripts/bench4_pipeline.py`](scripts/bench4_pipeline.py), metrics в [`scripts/autopilot/encode.py`](scripts/autopilot/encode.py)). Хост — [`scripts/bench_host_stats.py`](scripts/bench_host_stats.py), но смотреть **три диска сразу**: SD, Data, Kingston.

Куда писать, пока идёт прогон: `Output/Bench5/` и кэш `bench5/`. После publish копия на Kingston `AutoPilot/bench5/`. Логи переживают очистку кэша.

**Harvest A–D, на каждый файл:** имя, байты, wall, MB/s, источник и назначение тома. В сумму фазы: files, bytes, wall, MB/s, min/avg/max MB/s по файлам.

**Spill C и D, периодический снимок (~1 с) в `status.json` и строка в лог:**
- SD: bytes_done, MB/s мгновенный и средний, текущий файл
- буфер: файлов и байт сейчас, потолок, свободно на Data
- drain: bytes_done, MB/s, очередь файлов, отставание от copy
- пауза SD: `paused=true/false`, причина (`buffer_cap` / `data_reserve`), накопленные секунды ожидания
- overlap: сколько секунд copy и drain шли вместе

**События в лог сразу:** старт/финиш фазы, `card_ejectable` (wall и байты), `sd_pause` / `sd_resume`, `drain_caught_up`, нехватка места, ошибка copy.

**Зонды:** sequential read SD и write Kingston — wall, MB/s, размер блока.

**Encode с Kingston, на сегмент:** как bench4 — wall, duration, realtime×, `speed`, fps, drop/dup, число `-i`, размер выхода, `input_source=kingston`, том записи. ffmpeg `-loglevel` не `error`, stderr целиком на сегмент. Concat: wall и размер.

**HostMonitor:** CPU/RAM плюс iostat/занятость SD + Data + Kingston на каждой фазе; SVG по фазам как в bench4.

**Дашборд:** см. раздел «Дашборд: путь файла от SD до дуо». Живые ряды MB/s и паузы плюс инвентарь, размеры и текущие пути.

**Отчёт LATEST.md:** для каждой фазы назвать узкое место одним правилом:
- A медленный → чтение SD или запись Data
- B медленный при быстром A → запись Kingston
- C: time-to-eject ≈ A, drain дольше → карта свободна, хвост на Kingston
- D: большая доля `sd_pause` → буфер/drain не успевает, на полной карте time-to-eject вырастет
- encode realtime× заметно ниже 3.82× → чтение Kingston или конкуренция, не harvest

Без этих рядов средняя MB/s недостаточна для рекомендации в прод.

## Дашборд: путь файла от SD до дуо

Дашборд bench4 слишком короткий (фаза + итог). Bench5 делать ближе к bench1: живой инвентарь и таблица клипов, плюс карта хранения. Страница [`Output/Bench5/bench5.html`](Output/Bench5/bench5.html) на `:8796`, poll `status.json`. Правило UI sync: новое поле runner сразу на странице.

Показать весь путь trip 4, не только текущий процент.

**1. Инвентарь исходников (ещё до harvest)**  
После плана поездки записать в `status.json` список клипов Front+Back:
- имя, камера, seq, длительность, размер
- путь на SD (`/Volumes/NO NAME/Normal/...`)
- сумма: число файлов, GiB Front / Back / всего, длительность поездки

Таблица клипов как в [`Output/Bench/bench.html`](Output/Bench/bench.html): sticky header, прокрутка, подсветка текущего файла.

**2. Карта хранения (где лежит сейчас)**  
Отдельная панель томов с путём, занято bench5, свободно на томе:
- SD `/Volumes/NO NAME` — оригиналы, пока карта в ридере
- Data `~/Library/Caches/023_AutoPilot/bench5/` — spill-буфер (временно)
- Kingston `{media}/bench5/originals/` — снятые оригиналы
- Kingston `{media}/bench5/work/` — сегменты encode
- Kingston `{media}/bench5/` — итоговое дуо и логи

Для каждого тома: сколько файлов bench5 сейчас лежит и их суммарный размер. После `card_ejectable` явно: «карту можно вынуть», оригиналы уже не только на SD.

**3. Как файлы перемещаются**  
Живая лента текущего шага: `copy SD→буфер`, `drain буфер→Kingston`, `copy SD→Kingston`, `encode`, `concat`. Для текущего файла: имя, размер, откуда путь, куда путь, bytes_done, MB/s.

В таблице клипа колонки состояния по активной фазе harvest:
- `sd` / `buffer` / `kingston` / `gone_from_buffer`
- размер не меняется при copy (оригинал)
- время copy и drain, MB/s

Итог фазы: сколько файлов ушло с SD, сколько ещё в буфере, сколько уже на Kingston.

**4. Сжатие encode → финал**  
После harvest таблица сегментов: id, длительность, входные клипы (имена или count), размер входа (сумма оригиналов сегмента), размер выхода, realtime×, путь сегмента на Kingston.

Concat: список сегментов → путь дуо, размер дуо, коэффициент сжатия дуо / сумма оригиналов trip.

Карточка «было → стало»: оригиналы trip GiB на SD → оригиналы на Kingston → сумма сегментов → дуо. YouTube в этом bench нет — финал = дуо на Kingston.

**5. Сравнение harvest A–D и узкие места**  
Таблица прогонов: wall, time-to-eject, MB/s SD, пауза SD, drain wall, куда легли файлы. Ряды host stats по SD / Data / Kingston.

`status.json` держать достаточным для этой страницы: `inventory`, `volumes`, `clips[]` с путями и `location`, `transfer` текущего файла, `harvest_runs[]`, `segments[]`, `duo`, `phase`. Тяжёлые per-file логи можно дублировать в `results_latest.json`; дашборд не должен читать весь run.log.

Дашборд поднимать без `&`: `python3 scripts/bench5_web.py --restart --open`, затем проверка pid/port/`curl` 200.

После прогона: [`Output/Bench5/LATEST.md`](Output/Bench5/LATEST.md) с таблицей A–D (wall, MB/s, time-to-eject, паузы SD), encode vs bench4, названное узкое место каждой фазы, рекомендация для прода (spill vs copy-to-Kingston vs encode-from-SD). Копия артефактов на Kingston, очистка внутреннего кэша bench5. Один проход по [`README.md`](README.md) и [`BACKLOG.md`](BACKLOG.md).

## Что не входит

- Боевой `run_pass` / флаг stage в проде
- Полный съём неопубликованных ~160 GiB или всей карты
- YouTube, реестр, Event/Parking
- Смена кодека/битрейта
- Долгое хранение оригиналов на Data
- Остановка Happ

Полный съём карты — следующий шаг после того, как bench5 подтвердит time-to-eject и spill с потолком буфера.