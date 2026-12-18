---
name: iCloud status repo
overview: Приватный репозиторий хранит снимок выгрузки без имён файлов и абсолютных путей. Выгрузка сама пушит его при смене фазы и не чаще раза в 5 минут, а в документации 023_AutoPilot фиксируются термин, ADR и порядок публикации.
todos:
  - id: publish-module
    content: Модуль redact + throttle + git push в scripts/icloud_status_publish.py
    status: completed
  - id: hook-offload
    content: Фоновый вызов после flush_status, сбой не останавливает копирование
    status: completed
  - id: private-repo
    content: Создать private cuthbertnogood/icloud-offload-status, README и первый снимок с диска без перезапуска сервера
    status: completed
  - id: docs
    content: CONTEXT.md, ADR 0004, раздел в icloud-offload-k-data-2.md и строка в PROJECT_CONFIGURATION.md
    status: completed
isProject: false
---

# Снимок выгрузки в приватном репозитории

## Что уже решено

- **Снимок выгрузки** — цифры страницы статуса целиком (фаза, тома, прогресс, прогнозы, связь с iCloud, свободное место, счётчики ошибок, `updated_at`). Это не «копирование с SSD» и не журнал сверки.
- Без имён файлов и без абсолютных путей. Журнал `log`, `activity`, `current_file`, `errors`, `backup_root`, `failed.log` и `volumes.*.path` в снимок не попадают. Строка с `/` или `\` (сообщение, текст ошибки, `icloud.detail`) вычищается.
- Публикует сама выгрузка, не launchd. Сразу при смене фазы и на первом сбросе статуса после старта процесса. Иначе не чаще раза в 5 минут, и только если изменились цифры, а не часы (`updated_at`, `icloud.checked_at`, мелькающий `rate`).
- Ошибка или зависание `git push` пишется в лог выгрузки и копирование не останавливает. Push идёт в фоне, с таймаутом, без удержания замка статуса.
- Остановленный процесс — снимок замирает. Отдельного наблюдателя за `bird` нет.
- Репозиторий: приватный [cuthbertnogood/icloud-offload-status](https://github.com/cuthbertnogood/icloud-offload-status). Рабочая копия: `/Users/cuthbert/work/cursor/icloud-offload-status` (не внутри публичного `023_AutoPilot`). Путь можно переопределить `ICLOUD_STATUS_REPO`.
- Если каталога репозитория нет, выгрузка один раз пишет в лог и идёт дальше.

Живой сервер выгрузки не перезапускаем. Он не подхватит новый код, а новый процесс не читает `status.json` с диска: первый же сброс затёр бы текущие цифры (копирование с SSD уже `done`, в локальной папке ещё ~66 ГБ). Первый снимок снимаем одноразово с диска. Дальше пушит уже процесс, запущенный с новым кодом.

Коммиты публичного `023_AutoPilot` не делаем, пока об этом не попросят. Коммиты и push приватного репозитория — это и есть сохранение снимка.

```mermaid
flowchart LR
  offload[Выгрузка flush_status]
  redact[Снимок без путей]
  repo[icloud-offload-status]
  offload --> redact
  redact -->|"фаза или 5 мин"| repo
```

## Код

Новый модуль [`scripts/icloud_status_publish.py`](scripts/icloud_status_publish.py): `redact_status`, решение «пора ли пушить», запись `status.json` в соседний репозиторий, `git add` / `commit` / `push` с таймаутом.

В [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py) после успешного `flush_status` (уже вне записи файла) ставится фоновая публикация. Сообщение коммита — фаза снимка, без путей.

В приватном репозитории: `README.md` (что это за снимок, кто его пишет, чего в нём нет) и `status.json`.

## Документация в 023_AutoPilot

- [`CONTEXT.md`](CONTEXT.md) — термин **Снимок выгрузки**. `_Avoid_`: статус копирования, журнал сверки.
- [`docs/adr/0004-icloud-offload-status-repo.md`](docs/adr/0004-icloud-offload-status-repo.md) — почему отдельный приватный репозиторий, а не файл в публичном `023_AutoPilot` и не только локальный `status.json`. Короткий формат, как [`docs/adr/0003-offload-forecast-is-the-longer-stage.md`](docs/adr/0003-offload-forecast-is-the-longer-stage.md).
- Раздел в [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md): куда пушится снимок, как часто, что вырезано, что остановленный процесс снимок не двигает.
- Строка в карте [`docs/PROJECT_CONFIGURATION.md`](docs/PROJECT_CONFIGURATION.md) рядом с выгрузкой K-DATA.