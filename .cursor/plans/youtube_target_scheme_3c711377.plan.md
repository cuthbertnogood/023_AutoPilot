---
name: "YouTube target scheme"
overview: "Зафиксировать целевой продукт AutoPilot: три публикации на YouTube за проход (новые Normal одним дуо с главами, Event, Parking), реестр опубликованных клипов в новом приватном GitHub-репо, без реализации загрузчика."
todos:
  - id: "glossary-context-map"
    content: "DESCRIPTION.md: публикация / проход / реестр клипов / глава; CONTEXT-MAP.md на DESCRIPTION и iCloud CONTEXT"
    status: pending
  - id: "architecture-target"
    content: "ARCHITECTURE.md + строка цели в README.md: 3 публикации за проход, фильтр реестра, главы"
    status: pending
  - id: "adrs-config"
    content: "ADR 0009 приватный реестр, ADR 0010 три публикации за проход; указатель в PROJECT_CONFIGURATION.md"
    status: pending
isProject: false
---

# Целевая схема: дуо → YouTube и реестр клипов

Гриль закрыт. Пишем решение в канон проекта (не код, не YouTube API).

## Зафиксированные решения

- **Проход** смонтированной карты даёт до трёх **публикаций** на YouTube: одно дуо из всех ещё не опубликованных Normal-клипов, одно Event, одно Parking. Следующий проход — новые видео, не дописка в старые.
- Внутри по-прежнему **клип → поездка → дуо**. Поездка — внутренняя нарезка карты (Normal по `seq`, Event/Parking — одна на режим, [ADR 0002](docs/adr/0002-event-and-parking-are-one-trip.md)). На канал Normal-поездки не дробятся.
- В склейку идут **только клипы, которых нет в реестре**. Дырки в таймлайне допустимы. Имя файла = ключ (`NO…F.MP4`). Нет клипов в режиме — публикации этого режима нет.
- Пара камер: минута есть, если хотя бы одна сторона ещё не опубликована; вторая — чёрный кадр. В реестр после успеха попадают только реально взятые файлы.
- Клип **опубликован**, когда YouTube вернул video id. Дуо на Kingston — не публикация. Удаление видео с канала реестр **не** откатывает.
- Normal на YouTube: склейка по возрастанию `seq`, jump cut на стыках; **главы** — таймкоды исходных поездок, из которых в это видео вошёл хотя бы один клип. Кадр дуо как в [ARCHITECTURE.md](ARCHITECTURE.md) (vstack 1920×2160, звук Front) — не переоткрываем.
- **Реестр клипов**: только опубликованные (имя, youtube id, время, режим, камера). Живая карта SD — по-прежнему источник «что на флешке». Хранение: **новый приватный GitHub-репо + локальный git-клон**. Не флешка, не публичный `023_AutoPilot`, не [icloud-offload-status](docs/adr/0004-icloud-offload-status-repo.md).

```mermaid
flowchart TB
  SD[live_SD_card]
  Ledger[clip_registry_private_git]
  SD --> Filter[unpublished_clips]
  Ledger --> Filter
  Filter --> DualN[dual_Normal]
  Filter --> DualE[dual_Event]
  Filter --> DualP[dual_Parking]
  DualN --> YT[YouTube_video_id]
  DualE --> YT
  DualP --> YT
  YT --> Ledger
```

## Куда писать (канон)

Видео-словарь — [DESCRIPTION.md](DESCRIPTION.md), не iCloud-[CONTEXT.md](CONTEXT.md) («заливка» там про Kingston). Два контекста уже есть: завести корневой [CONTEXT-MAP.md](CONTEXT-MAP.md) со ссылками на оба.

| Файл | Что добавить |
|---|---|
| [DESCRIPTION.md](DESCRIPTION.md) | **Публикация**, **проход**, **реестр клипов**, **глава**. _Avoid_: ролик, заливка (для YouTube), карта клипов |
| [CONTEXT-MAP.md](CONTEXT-MAP.md) | AutoPilot → DESCRIPTION.md; выгрузка iCloud → CONTEXT.md |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Целевой продукт сверху: 3 публикации / проход, фильтр по реестру, главы, имена `dual/` без `normal_runN` как конечного артефакта канала |
| [README.md](README.md) | Цель: уникальные клипы карты → дуо → YouTube |
| `docs/adr/0009-clip-registry-private-github.md` | Реестр не на SD и не в публичном репо |
| `docs/adr/0010-youtube-three-publications-per-pass.md` | Не одно видео на Normal-поездку; пометка только после youtube id |
| [docs/PROJECT_CONFIGURATION.md](docs/PROJECT_CONFIGURATION.md) | Указатель на будущий приватный репо (путь клона — когда заведём) |

Не создавать репозиторий реестра, не писать загрузчик, не менять `concat_normal_run.py`. Целевые имена `dual/normal_runN.mp4` в ARCHITECTURE заменить на «одно Normal-дуо за проход».

## Глоссарий (черновик для DESCRIPTION.md)

- **Публикация** — одно видео на YouTube за проход и режим. Не дуо-файл на диске и не заливка в iCloud.
- **Проход** — обработка живого тома карты: фильтр по реестру → дуо → публикации.
- **Реестр клипов** — приватный git опубликованных имён; не карта SD (`sd_map.html`).
- **Глава** — таймкод поездки в описании Normal-публикации.
