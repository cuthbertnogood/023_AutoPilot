# Медиа-корень из paths.json, не жёсткий K-DATA-2

[ADR 0001](0001-media-root-on-k-data-2.md) зафиксировал `/Volumes/K-DATA-2/AutoPilot` (ExFAT). На рабочей машине (2026-12) тяжёлые артефакты бенча и `trips/` пишутся на **`media.volume_mount`** из [`paths.json`](../../paths.json) — сейчас `/Volumes/kingston-cuthbert/AutoPilot` (APFS). Тома **K-DATA** / **K-DATA-2** — линия iCloud offload, не путь прод-видео.

**Решение:** медиа-корень = `media.volume_mount` + `media.root_subdir` через [`scripts/autopilot_paths.py`](../../scripts/autopilot_paths.py). Нет смонтированного тома — явная ошибка, без тихого fallback в `~/Library/Caches`. Файлы **прохода** YouTube: `passes/<pass_id>/` на медиа-томе; после успешного `registry push` каталог прохода удаляется. Перед стартом — проверка свободного места.

**Внутренний кэш** (`~/Library/Caches/023_AutoPilot`, `bench.split_stage_out`) — только **бенчи** и опциональный stage ([ADR 0009](0009-trip-merge-one-shot-staged.md)), не целевой контур публикации на полную карту (~50+ GB дуо при 16 Mbit/s).

Лёгкие JSON/дашборды остаются в `Output/Bench/`, `Output/Bench2/` в репозитории.

**Considered:** переписать 0001 на месте без нового номера (отвергнуто — история ExFAT/K-DATA-2); писать дуо на внутренний SSD (отвергнуто).

**Consequences:** при смене тома достаточно обновить `paths.json` (или `paths.local.json`) и `data_sources.yaml`; 0001 помечен как заменённый этим ADR.