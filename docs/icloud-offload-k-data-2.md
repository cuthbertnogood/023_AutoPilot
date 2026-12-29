# Выгрузка K-DATA и K-DATA-2 в iCloud Drive

Как скопировать пользовательские файлы с томов **K-DATA** и **K-DATA-2** (Kingston XS2000) в iCloud Drive, сверить SHA-256 и после заливки освободить диск, чтобы не забить внутренний SSD.

Оригиналы на внешнем диске скрипт **не удаляет**. Удалять вручную только после проверки на [icloud.com](https://www.icloud.com).

## Куда кладётся копия

В Finder: **iCloud Drive → BACKUP_V2 → K-DATA** и **BACKUP_V2 → K-DATA-2**. Папку `BACKUP_V2` скрипт создаёт сам (старый каталог `BACKUP` не используется).

Копирование с SSD всегда целится в **`BACKUP_V2`**. Файлы **≥ 100 МБ**, уже лежащие в локальной папке iCloud, воркер заливки может временно убрать в `~/Library/Caches/023_AutoPilot/icloud/quarantine_local/…` (журнал `quarantine.jsonl`), чтобы в `BACKUP_V2` оставался примерно один крупный файл на заливку. Застрявшую мелочь (<100 МБ) воркер может протолкнуть через `_offload_batch` (перемещение без перезаписи байтов).

Пока идёт запись, файл лежит вне iCloud:

```text
/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/<хеш>.icloud-offload.partial
```

Карантин (крупные и лишние локали) и полка после сбоя заливки лежат в одном кэше:

```text
/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/quarantine_local/K-DATA/…
/Users/cuthbert/Library/Caches/023_AutoPilot/icloud/upload_shelf/K-DATA/…
```

Журналы: `…/quarantine_local/quarantine.jsonl`, `…/upload_shelf/shelf.jsonl`. Остатки batch-heal — в `…/upload_shelf/_offload_batch/`.

После сверки хеша — в локальной папке iCloud. Там же он остаётся, пока облако не примет файл и не наступит освобождение диска:

```text
/Users/cuthbert/Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2/K-DATA/…
/Users/cuthbert/Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2/K-DATA-2/…
```

Старая папка `iCloud Drive/K-DATA` в корне не используется.

## Запуск

Подключите SSD. На Mac должны быть смонтированы `/Volumes/K-DATA` и `/Volumes/K-DATA-2`. Скрипт **сам перемонтирует их только для чтения** (или заранее: `./scripts/mount_kingston_readonly.sh`). Запись на Kingston из проекта по умолчанию запрещена; исключение — `AUTOPILOT_KINGSTON_RW=1` для тестов.

Включено «Оптимизировать хранилище Mac» (`defaults read com.apple.bird optimize-storage` → `1`).

```bash
cd /Users/cuthbert/work/cursor/023_AutoPilot
./scripts/run_icloud_offload.py
```

Откроется `http://127.0.0.1:8792/`. В блоке **Тома и iCloud** под iCloud — карточка **Яндекс (якоря)** (файлы/байты в локальной папке Disk и список путей `restore_to_ssd`; API `GET /api/yandex/anchors`). Карточка iCloud показывает **объём на диске** и **логический размер** всего iCloud Drive (симлинки наружу не считаются), плюс две плашки: **связь** (`brctl quota`, ~15 с) и **очередь в BACKUP** (файлы ещё не `dataless`). Полоска жёлтая, пока очередь есть; зелёная — связь есть и очереди нет; красная — нет связи. Те же числа очереди подставляются в **Прогнозы**, когда копирование уже завершено. См. [`docs/adr/0004-backup-queue-from-walk.md`](adr/0004-backup-queue-from-walk.md).

SSD можно подключить **до или после** запуска:

1. Скрипт **ждёт** появления томов **K-DATA** и **K-DATA-2** (в журнале и на странице каждые ~3 с).
2. После подключения скрипт выключает Spotlight на обоих томах, удаляет с диска `.Spotlight-V100` и создаёт `.metadata_never_index`, затем монтирует их **read-only**. Если `mdutil` не может выключить индексацию без прав администратора, появится один запрос пароля. Если монтирование сбоит, после каждой попытки проверяется, что каталог тома открывается. Пока он недоступен, том отключается и подключается снова, не больше 10 раз. Если один том так и не поднялся, работа продолжается по тем дискам, которые остались смонтированы.
3. Статус «готово к копированию» — нажмите **Начать**. **Пауза** / **Остановить** — во время копирования.

**Окно очистки** (кнопка на странице): копирование встаёт, тома **K-DATA** и **K-DATA-2** на время открываются на запись — удаляйте лишнее в Finder сами. Скрипт с SSD ничего не стирает. **Закончить очистку** снова включает read-only, делает новый скан и продолжает выгрузку, если она уже шла и не стояла на **Паузе**. Это не та же кнопка, что **Пауза**: пауза не даёт записи на диск.

`./scripts/run_icloud_offload.py` держит сервер в этом терминале. Ctrl+C, SIGTERM или закрытие терминала останавливает сервер и дочерние процессы (`find`, `brctl` и остальные). Лог: `Output/iCloudOffload/icloud_offload.log`.

Повторный запуск или `python3 scripts/icloud_offload.py --restart --open` сначала гасит старые процессы (сервер, воркер заливки, слушатель порта) и снова держит UI в этом терминале. Остановка без нового запуска: `python3 scripts/icloud_offload.py --stop`.

Состояние и журнал сверки: `Output/iCloudOffload/manifest.jsonl`, `status.json`. Лог сервера: `Output/iCloudOffload/icloud_offload.log`.

## Снимок в GitHub (приватно)

История прогресса лежит в приватном репозитории [cuthbertnogood/icloud-offload-status](https://github.com/cuthbertnogood/icloud-offload-status): **`status.json`** (**снимок выгрузки** — цифры страницы статуса без журнала путей и `current_file`) и **`map.json`** + **`map.html`** (карта квадратов как на `http://127.0.0.1:8792/`, с относительными путями файлов на Kingston).

Пока работает `icloud_offload`, снимок обновляется сам: сразу при смене фазы, при первом сбросе статуса после старта процесса, иначе не чаще раза в 5 минут, если изменились цифры (не только метки времени). Ошибка `git push` попадает в лог выгрузки и не останавливает копирование. Если сервер выгрузки остановлен, снимок в GitHub замирает, даже если iCloud продолжает принимать файлы.

Рабочая копия git по умолчанию: `~/work/cursor/icloud-offload-status`. Другой путь: переменная `ICLOUD_STATUS_REPO`. Одноразово с диска:

```bash
python3 scripts/icloud_status_publish.py --once
```

Подробнее о выборе репозитория: [`docs/adr/0004-icloud-offload-status-repo.md`](adr/0004-icloud-offload-status-repo.md).

На той же странице — карта файлов (квадрат = файл на диске):

| Цвет | Состояние |
|---|---|
| серый | только на диске |
| жёлтый | скопировано в `BACKUP_V2`, SHA-256 совпал, iCloud ещё не подтвердил |
| голубой | попало на iCloud (`brctl` принял файл), байты ещё на Mac |
| зелёный | проверено и гарантированно в iCloud: хеш в журнале и файл `dataless` после `brctl evict` |
| розовый | **облачный якорь**: размер совпал в локальной папке Яндекса `~/Yandex.Disk.localized/BACKUP/k-data/…` после подтверждённого сбоя iCloud — для выгрузки файл готов, bird его больше не получает; клиент Yandex Disk дольёт в облако сам. Журнал `Output/iCloudOffload/storage_locations.jsonl`, поле `restore_to_ssd` — куда класть при сборке с облака на Kingston. См. [`docs/adr/0006-yandex-failure-mirror-anchor.md`](adr/0006-yandex-failure-mirror-anchor.md) |

Имя в iCloud Drive может быть короче исходника (лимит 255 байт UTF-8). Карта находит такого соседа через `locate_dest` и не рисует серый квадрат плюс фиолетовый дубль.

## Как работает скрипт

1. Сканирует оба тома (пропускает `$RECYCLE.BIN`, `.Trashes`, `.DS_Store`, `._*`, `~$*`, `Thumbs.db` и системный мусор). Пока файл дописывается, байты лежат в `~/Library/Caches/023_AutoPilot/icloud`, не в iCloud Drive. В `BACKUP_V2/` файл попадает целиком, после записи и сверки хеша. Если заливку в iCloud подтвердить нельзя (при живой связи), включается **зеркало сбоев** в локальную папку Яндекса; пачковое зеркало при `reconnecting` не запускается. Бэклог `no_source` воркер повторяет после пачки и не уходит в «готово», пока очередь зеркала не пуста или источник снова не появился; `guaranteed` в iCloud в эту очередь не входит.
2. Копирует пачками (до ~40 ГБ и не больше, чем свободно на `/` минус 15 ГБ). Следующая пачка может начаться, пока предыдущая ещё заливается, если на диске свободно больше 15 ГБ; иначе скрипт ждёт в окне заливки.

На странице статуса блок **Прогнозы**: (1) копирование с SSD — остаток всего плана; (2) локальная папка iCloud — очередь байт в BACKUP, ещё не `dataless`; (3) заливка в iCloud — остаток до `dataless` по скорости заливки; **До конца** — большее из (1) и (3), не сумма.
3. Для каждого файла: копия в iCloud, один `fsync` в конце (и при паузе), повторный SHA-256, запись в `manifest.jsonl`. Чтение с Kingston — с `F_NOCACHE`.
4. `brctl evict` вызывается только после того, как File Provider видит файл как `isUploaded` и уже не `isUploading`. Вызов раньше этого даёт NSFileProviderError −2008 («невозможно исключить») и останавливает заливку в bird.
5. После успешного `brctl evict` файл становится `dataless`, место на диске освобождается. Пока в `BACKUP` есть локальные файлы и ~10 минут нет прогресса (нет upload-сокетов у `bird`/`cloudd` и очередь байт не уменьшается), скрипт сам перезапускает `bird`+`cloudd`; после трёх пустых попыток — ещё `fileproviderd`. Флаги `brctl`/`isUploading` сами по себе не считаются прогрессом: на зависшей очереди они часто остаются «активными» без сети.

Тома **K-BOOT** не копируются.

Прежний медиа-корень `/Volumes/K-DATA-2/AutoPilot` копируется вместе с остальным томом. Новые тяжёлые mp4 пишутся в медиа-корень из [`paths.json`](../paths.json), вне контура выгрузки — см. [`docs/adr/0014-media-root-from-paths-config.md`](adr/0014-media-root-from-paths-config.md).

## Ручной порядок (без скрипта)

Если нужна одна папка вручную, как раньше:

```bash
DEST="$HOME/Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2/K-DATA-2"
mkdir -p "$DEST"
ditto "/Volumes/K-DATA-2/Distrib" "$DEST/Distrib"
```

Не `mv` между томами. После заливки в Finder:

```bash
find "$DEST/Distrib" -type f -exec brctl evict {} \;
```

Пока файлы не видны на icloud.com и `brctl evict` не прошёл, оригинал на SSD не удалять.

## Конфликты синхронизации

Скан и разрешение «conflicted copy» в `BACKUP_V2`: [icloud-conflicts.md](icloud-conflicts.md). Воркер заливки по умолчанию только **dry-run**; apply через `ICLOUD_CONFLICT_RESOLVE_APPLY=1`.

## icloud-tools (status / download / pin)

CLI [icloud-tools](https://github.com/icanhasjonas/icloud-tools) (macOS 14+) дополняет `brctl` в offload: статус облачных файлов, принудительная загрузка, pin каталога `BACKUP_V2`.

```bash
brew tap icanhasjonas/tap && brew trust icanhasjonas/tap/icloud-tools && brew install icloud-tools

./scripts/icloud_tools_status.sh              # рекурсивный status BACKUP_V2
./scripts/icloud_tools_status.sh --cloud      # только cloud-only
./scripts/icloud_tools_download.sh            # materialize BACKUP_V2 (-j 8)
./scripts/icloud_tools_pin.sh                 # «Всегда загружать» для BACKUP_V2
./scripts/install_icloud_tools_agents.sh      # LaunchAgents (расписание ops)
```

Когда вызывать **download**: застрявшая заливка, перед офлайн-копией важного дерева. **pin** — если не хотите, чтобы «Оптимизировать хранилище» вытесняло `BACKUP_V2`. После успешной заливки offload по-прежнему **evict** через `brctl` в воркере; ежедневный download в launchd — опциональная ops-задача, не часть каждой пачки.

Подробнее: [ICLOUD_TOOLS.md](https://github.com/cuthbertnogood/icloud-upload-eval/blob/main/ICLOUD_TOOLS.md).

## Устранение неполадок

Симптомы, диагностика, заливка bird, карантин крупных файлов и журнал наблюдений: [icloud-offload-repair-runbook.md](icloud-offload-repair-runbook.md).