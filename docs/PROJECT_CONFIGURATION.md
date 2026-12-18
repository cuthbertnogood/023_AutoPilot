# Конфигурация проекта 023_AutoPilot

Где лежат настройки агента, планы и рабочие пути. Термины видео — в [`DESCRIPTION.md`](../DESCRIPTION.md). Решение про медиа-корень — в [`docs/adr/0001-media-root-on-k-data-2.md`](adr/0001-media-root-on-k-data-2.md).

## Карта

| Что | Где |
|---|---|
| Планы реализации | [`.cursor/plans/*.plan.md`](../.cursor/plans) |
| Глобальные планы Cursor (CreatePlan) | `~/.cursor/plans/*.plan.md` |
| Хук синхронизации планов | [`.cursor/hooks/sync_cursor_plans.py`](../.cursor/hooks/sync_cursor_plans.py) |
| События хука | [`.cursor/hooks.json`](../.cursor/hooks.json) |
| Правила агента | [`.cursor/rules/`](../.cursor/rules) |
| Навык входа на 4PDA | [`.cursor/skills/4pda-login/`](../.cursor/skills/4pda-login) |
| Источники данных | [`data_sources.yaml`](../data_sources.yaml) |
| Тяжёлые mp4 | медиа-корень, не репозиторий |
| K-DATA / K-DATA-2 → iCloud `BACKUP/` | [`docs/icloud-offload-k-data-2.md`](icloud-offload-k-data-2.md), `./scripts/run_icloud_offload.py` |
| Тесты `uploader.py` (icloud-upload-eval) | `./scripts/run_icloud_uploader_tests.sh` (создаёт `.venv`, ставит `requirements-dev.txt`) |
| Модуль заливки + конфликты | [`scripts/uploader.py`](../scripts/uploader.py), [docs/icloud-conflicts.md](icloud-conflicts.md) |
| icloud-tools обёртки | `scripts/icloud_tools_*.sh`, `scripts/install_icloud_tools_agents.sh`, plist в [`scripts/launchd/`](../scripts/launchd) |
| Снимок выгрузки (приватный git) | [github.com/cuthbertnogood/icloud-offload-status](https://github.com/cuthbertnogood/icloud-offload-status), `~/work/cursor/icloud-offload-status`, [`docs/adr/0004-icloud-offload-status-repo.md`](adr/0004-icloud-offload-status-repo.md) |

## Планы

Каноническая копия для этого репозитория — `.cursor/plans/`. Cursor CreatePlan по-прежнему пишет в `~/.cursor/plans/`. Хук держит пару файлов с одним именем в одном состоянии.

Срабатывает:

- `afterFileEdit` — только если изменённый файл это `*.plan.md` в одной из двух папок;
- `sessionStart`, `stop`, `sessionEnd` — полный проход по обеим папкам.

Правила копии:

- В репозиторий попадает глобальный план, только если в тексте есть путь этого workspace, имя папки `023_AutoPilot` или маркер проекта (`data_sources.yaml`, `Input/Info/`, `CARD_SUMMARY_from_sd`, `bench_web_dashboard`, `concat_normal_run.py`, `sd_card_map.py`).
- Если файл есть только локально, он копируется в `~/.cursor/plans/`.
- Если обе стороны есть и текст разный, побеждает более новый mtime (зазор 0.5 с). На `afterFileEdit` побеждает только что изменённая сторона.
- Глобальный файл без маркеров этого workspace не импортируется. Он перезаписывается локальной копией только когда у обеих сторон одно и то же поле `name:` во frontmatter (тот же план). Иначе чужой план не трогаем.
- Файлы с точкой в начале имени (метка `.sync_session_start`) не синхронизируются.

Отключить: `SYNC_CURSOR_PLANS=0`.

Проверка из корня репозитория:

```bash
printf '%s' '{"hook_event_name":"sessionStart","cwd":"'"$PWD"'"}' \
  | .cursor/hooks/sync_cursor_plans.py
```

На `sessionStart` скрипт пишет в stdout JSON с `additional_context` и обновляет `.cursor/plans/.sync_session_start`.

## Правила агента

| Файл | Когда |
|---|---|
| `token-economy.mdc` | всегда: короткие чтения и поиск |
| `context-hygiene.mdc` | всегда: мелкие патчи, новый чат на новую тему |
| `project-plans-location.mdc` | всегда: планы только в `.cursor/plans` и синхронизация выше |
| `bench-web-start.mdc` | `scripts/bench_web.py`, `Output/Bench/**`: как поднимать дашборд |

## Данные и медиа

[`data_sources.yaml`](../data_sources.yaml) описывает живые тома:

- карта 70mai — `/Volumes/NO NAME`;
- медиа-корень — `/Volumes/K-DATA-2/AutoPilot` (Kingston XS2000, том **K-DATA-2**).

`scripts/bench_work.py` берёт медиа-корень так:

1. `AUTOPILOT_MEDIA_ROOT`, если каталог уже существует (для тестов);
2. иначе `/Volumes/K-DATA-2/AutoPilot`, и только если `/Volumes/K-DATA-2` смонтирован.

Если тома нет, скрипт завершается с ошибкой. Тихого перехода в `~/Library/Caches` нет.

Раскладка медиа-корня:

- `bench/work/staged/`, `bench/work/out/` — бенч;
- `trips/` — поездки шага 1;
- `dual/` — зарезервирован под дуо.

Метрики и HTML дашборда остаются в [`Output/Bench/`](../Output/Bench).

Тома `K-DATA` и `K-DATA-2` можно копировать в iCloud Drive `BACKUP/` скриптом с веб-статусом и картой файлов (на диске / скопировано / на iCloud / проверено). Перед копированием скрипт выключает Spotlight на этих томах и удаляет `.Spotlight-V100`. После заливки наступает освобождение диска (`brctl evict`). См. [`docs/icloud-offload-k-data-2.md`](icloud-offload-k-data-2.md).
