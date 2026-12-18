---
name: iCloud cache partials
overview: Недописанные копии выгрузки в iCloud больше не пишутся в репозиторий. Они идут в отдельный подкаталог кэша приложения, а в локальную папку iCloud файл попадает только целиком.
todos:
  - id: partial-path
    content: partial_for() пишет в ~/Library/Caches/023_AutoPilot/icloud и переносит старые partials из Output
    status: completed
  - id: docs-ui
    content: Обновить шаг «Копируется» на странице, ARCHITECTURE.md и docs/icloud-offload-k-data-2.md
    status: completed
isProject: false
---

# Временные копии iCloud — в кэш

Недописанный файл сейчас создаёт [`partial_for()`](scripts/icloud_offload_work.py) в `Output/iCloudOffload/partials`. Журнал, `manifest.jsonl`, `status.json` и страница остаются в `Output/iCloudOffload`. Меняется только место временной копии — как уже сказано в [ARCHITECTURE.md](ARCHITECTURE.md): байты, которых ещё нет в iCloud Drive, не лежат в репозитории.

## Куда писать

`/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/`

Рядом с уже существующим `bench/`, отдельный подкаталог только для этой выгрузки. Имя файла то же: 20 символов хеша пути назначения и суффикс `.icloud-offload.partial`.

Поток не меняется: запись во временный файл, в конце `partial.replace(dest)` в `~/Library/Mobile Documents/com~apple~CloudDocs/BACKUP/…`. До этого момента iCloud файл не видит.

```mermaid
flowchart LR
  SSD[K-DATA]
  Cache[Caches_023_AutoPilot_icloud]
  ICloud[iCloud_Drive_BACKUP]
  SSD --> Cache --> ICloud
```

## Правки

- В [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py) `partial_for()` создаёт и использует `~/Library/Caches/023_AutoPilot/icloud`. При старте копирования перенести уже лежащие файлы из `Output/iCloudOffload/partials` в этот каталог (те же имена), чтобы оборванная копия продолжилась, а не началась заново.
- На схеме в [`Output/iCloudOffload/index.html`](Output/iCloudOffload/index.html) шаг «2. Копируется» указывает этот путь вместо `Output/iCloudOffload/partials`.
- В [`docs/icloud-offload-k-data-2.md`](docs/icloud-offload-k-data-2.md) и в абзаце «Кэш перед iCloud» в [ARCHITECTURE.md](ARCHITECTURE.md) назвать подкаталог `icloud`.
