# Конфликты iCloud Drive (conflicted copy)

Краткая операционная памятка для offload. Полный разбор — в [CONFLICTS.md](https://github.com/cuthbertnogood/icloud-upload-eval/blob/main/CONFLICTS.md) (icloud-upload-eval).

## Что ищем

iCloud иногда создаёт копии с маркерами в имени, например:

`report (conflicted copy from MacBook Pro on 2026-12-16 10.20.15).pdf`

Реализация: [`scripts/uploader.py`](../scripts/uploader.py) — `find_conflicts()`, `resolve_all_conflicts()`, стратегии `newest` (по умолчанию), `local`, `keep_both`.

## Ручная проверка (BACKUP_V2)

```bash
BACKUP_V2="$HOME/Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2"

python3 scripts/uploader.py scan --dir "$BACKUP_V2"

# dry-run (ничего не удаляет)
python3 scripts/uploader.py resolve --dir "$BACKUP_V2" --strategy newest

# применить (удаляет проигравшую копию)
python3 scripts/uploader.py resolve --dir "$BACKUP_V2" --strategy newest --apply
```

Критичные файлы: сначала `keep_both` или ручной просмотр; не включайте `--apply` без dry-run.

## Автоматика воркера заливки

[`scripts/icloud_upload_worker.py`](../scripts/icloud_upload_worker.py) раз в **300 с** сканирует `BACKUP_V2` и вызывает `resolve_all_conflicts` с **`dry_run=True`**.

Чтобы реально применять стратегию `newest`:

```bash
export ICLOUD_CONFLICT_RESOLVE_APPLY=1   # 1 | true | yes
```

По умолчанию переменная не задана — только лог и dry-run.

## Риски

- Часто победитель выбирается без «conflicted copy» в имени — данных уже нет.
- Версии документов локальны на том Mac, где созданы; на других устройствах не гарантированы.
- При «Оптимизировать хранилище Mac» вытеснение может убрать локальные версии.