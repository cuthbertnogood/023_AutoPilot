---
name: AutoPilot plan sync
overview: "Добавить в 023_AutoPilot зеркалирование CreatePlan из ~/.cursor/plans в .cursor/plans по паттерну 100_Credits: Python-хук с content-match, hooks.json на sessionStart/stop/sessionEnd и alwaysApply rule."
todos:
  - id: add-sync-script
    content: Add .cursor/hooks/sync_cursor_plans.py adapted from Credits with AutoPilot STRONG_MARKERS
    status: completed
  - id: add-hooks-json
    content: Create .cursor/hooks.json with sessionStart/stop/sessionEnd → sync script
    status: completed
  - id: add-plans-rule
    content: Add alwaysApply .cursor/rules/project-plans-location.mdc
    status: completed
  - id: readme-note
    content: One-line README note about .cursor/plans mirror; smoke-run sync once
    status: completed
isProject: false
---

# Plan sync for 023_AutoPilot

## Context

Cursor CreatePlan всегда пишет в `~/.cursor/plans/` (`isProject: false`). Встроенной настройки «сохранять в проект» нет. В [100_Credits](file:///Users/cuthbert/work/cursor/100_Credits) это решено хуком, который копирует **только подходящие** `*.plan.md` в `.cursor/plans/`.

Скоуп: **только** [023_AutoPilot](file:///Users/cuthbert/work/cursor/023_AutoPilot). У 70mai не трогаем. Локальная папка уже есть (`.cursor/plans/bench_web_dashboard_8e5d67ea.plan.md`); `hooks.json` пока нет.

## Approach

Скопировать и адаптировать Credits-скрипт (не ConTestRadar bash: тот тянет планы по mtime и засоряет чужие репо).

```mermaid
flowchart LR
  CreatePlan --> Global["~/.cursor/plans/*.plan.md"]
  Hooks["sessionStart / stop / sessionEnd"] --> Sync["sync_cursor_plans.py"]
  Sync -->|"path / name / markers match"| Local[".cursor/plans/"]
```

## Files to add

1. **[`.cursor/hooks/sync_cursor_plans.py`](file:///Users/cuthbert/work/cursor/023_AutoPilot/.cursor/hooks/sync_cursor_plans.py)**  
   База: [`100_Credits/.cursor/hooks/sync_cursor_plans.py`](file:///Users/cuthbert/work/cursor/100_Credits/.cursor/hooks/sync_cursor_plans.py).  
   Заменить `STRONG_MARKERS` на AutoPilot-специфичные, например:
   - `023_AutoPilot`
   - `data_sources.yaml`
   - `Input/Info/`
   - `CARD_SUMMARY_from_sd`
   - `bench_web_dashboard` (уже локальный план)  
   Логика без изменений: match по абсолютному path workspace, имени папки, маркерам; `shutil.copy2` при новом/более новом файле; stamp `.cursor/plans/.sync_session_start`; opt-out `SYNC_CURSOR_PLANS=0`; на `sessionStart` — JSON `additional_context`.

2. **[`.cursor/hooks.json`](file:///Users/cuthbert/work/cursor/023_AutoPilot/.cursor/hooks.json)** (новый):
   - `sessionStart` / `stop` / `sessionEnd` → `.cursor/hooks/sync_cursor_plans.py`, timeout 30  
   Других хуков не добавляем.

3. **[`.cursor/rules/project-plans-location.mdc`](file:///Users/cuthbert/work/cursor/023_AutoPilot/.cursor/rules/project-plans-location.mdc)**  
   По образцу Credits: `alwaysApply: true`, канон `.cursor/plans`, упомянуть хук и fallback «если не подхватило — скопировать вручную».

## Docs / ignore

- В [README.md](file:///Users/cuthbert/work/cursor/023_AutoPilot/README.md) одна короткая строка про `.cursor/plans` + auto-mirror (в конце задачи, одним патчем).
- При необходимости добавить в ignore stamp/log мусор (`.sync_session_start`), если появится `.gitignore` / indexing ignore — без агрессивного исключения самих `*.plan.md`.

## Verify

- `python3 .cursor/hooks/sync_cursor_plans.py` с stdin JSON `{"hook_event_name":"sessionStart","cwd":".../023_AutoPilot"}` — создаёт/обновляет локальные планы с маркерами AutoPilot, не тащит чужие.
- После нового CreatePlan по AutoPilot: после stop/sessionEnd файл появляется в `.cursor/plans/`.
