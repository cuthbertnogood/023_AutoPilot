---
name: iCloud stage forecasts
overview: На странице выгрузки появится раздел из трёх прогнозов и одной суммы «до конца». Сумма — большее из оставшегося копирования с SSD и заливки всего, что ещё не dataless, а не сложение этих часов.
todos:
  - id: glossary-adr
    content: CONTEXT.md с терминами копии, локальной папки, заливки и прогноза до конца; ADR 0003 про max вместо суммы
    status: completed
  - id: forecast-math
    content: "Функция прогноза: очередь, скорость dataless, max двух ETA"
    status: completed
  - id: dataless-meter
    content: В прогоне копить прирост dataless по stat файлов пачки, без fileproviderctl
    status: completed
  - id: status-and-page
    content: Поле forecast в status.json и блок Прогнозы на странице
    status: completed
  - id: doc-sentence
    content: Поправить абзац про барьер пачки в docs/icloud-offload-k-data-2.md
    status: completed
isProject: false
---

# Прогнозы по этапам выгрузки

Термины фиксируем в новом [`CONTEXT.md`](CONTEXT.md). Решение про часы — в [`docs/adr/0003-offload-forecast-is-the-longer-stage.md`](docs/adr/0003-offload-forecast-is-the-longer-stage.md).

## Что означают строки

Байты с SSD пишутся на диск Mac один раз, в кэш, и сразу хешируются. В `BACKUP` готовый файл попадает переименованием. Недописанный файл в кэше остаётся в строке «с SSD», в очередь локальной папки он не входит.

- **С SSD** — как сейчас: ещё не сверенные байты всего плана (оба тома, 56 010 файлов) делятся на среднюю скорость копирования. Часы копятся только в фазе `copying` ([`RATE_ACTIVE_PHASES`](scripts/icloud_offload_work.py)).
- **В локальной папке iCloud** — очередь: уже в `BACKUP` и ещё не `dataless`. Число файлов и байт, без своих часов.
- **Заливка в iCloud** — байты плана, которые ещё не `dataless`, делятся на скорость появления `dataless`. Пока ни один байт в этом прогоне не стал `dataless`, строка «считаю…».
- **До конца** — `max(время с SSD, время заливки)`. Пока заливки нет, тоже «считаю…». Строка «с SSD» при этом уже показывает нижнюю границу.

При ровной скорости это то же число, что «по каждой оставшейся пачке взять большее и сложить пачки». Отдельные часы пачек не показываем. Следующая пачка в коде и так может стартовать, не дожидаясь `dataless`, если свободно больше 15 ГиБ ([`wait_upload`](scripts/icloud_offload_work.py) выходит с «места хватает, копирую дальше»).

Заголовок фазы (процент и часы копирования) не меняется.

```mermaid
flowchart LR
  SSD[KDATA] --> Cache[Cache]
  Cache --> Backup[BACKUP_local]
  Backup --> Cloud[dataless]
```

## Как мерить заливку

`fileproviderctl` на файл не вызываем. Прирост `dataless` смотрим `stat`-ом по файлам текущей пачки, которые уже лежат в `BACKUP`, тем же шагом около 5 с, что и ожидание заливки. Время в знаменателе идёт, только пока есть связь и нет паузы, включая фазу копирования: облако может принимать файлы, пока пачка ещё читается с SSD. Первая осмысленная скорость появится, когда файлы начнут становиться `dataless` (обычно к концу пачки, после `brctl evict`).

Очередь в байтах: сверенные байты минус `dataless` минус недописанный хвост текущего файла.

## Куда вывести

Блок «Прогнозы» в левой карточке [`Output/iCloudOffload/index.html`](Output/iCloudOffload/index.html), под существующими строками скорости. Данные — поле `forecast` в `status.json` из [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py). Формула `max` — отдельная функция рядом с `transfer_rate`.

Коротко назвать три строки в [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md). Фразу в доке «следующая пачка только после dataless» поправить: барьер — свободное место, не обязательно конец заливки.
