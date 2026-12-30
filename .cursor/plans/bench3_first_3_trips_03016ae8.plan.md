---
name: Bench3 first 3 trips
overview: "Остановить два текущих encode, ограничить проход первыми тремя Normal-поездками (~1ч03м) и прогнать bench3 полным циклом: карта → encode → concat → private YouTube → реестр."
todos:
  - id: stop-workers
    content: Остановить оба текущих worker/ffmpeg и проверить, что карта больше не читается encode
    status: completed
  - id: fix-registry-pull
    content: "Исправить pull_ff_only: git pull --ff-only origin main"
    status: completed
  - id: trip-limit-cli
    content: Добавить --modes/--max-trips и запрет второго worker; тест планировщика на 3 поездки
    status: completed
  - id: run-bench3
    content: "Спланировать и запустить bench3: Normal, 3 поездки, fast, private, полный цикл до YouTube и реестра"
    status: completed
  - id: report-youtube
    content: Дождаться загрузки и вернуть private URL, главы, video id и факт записи в реестр
    status: completed
isProject: false
---

# Bench3: полный цикл первых 3 поездок

## Что сейчас на карте

Длительности взяты из свежего плана [`20261230T001248Z`](/Volumes/kingston-cuthbert/AutoPilot/passes/20261230T001248Z/manifest.json) (правило паузы >120 с, не старый снимок [`Input/Info/sd_map.json`](Input/Info/sd_map.json) по `seq`).

Первые 5 Normal-поездок:

- Trip 1: 17 мин 41 с
- Trip 2: 18 мин 20 с
- Trip 3: 27 мин 25 с
- Trip 4: 50 мин 38 с
- Trip 5: 1 ч 13 мин
- Сумма пяти: **3 ч 07 мин**

Для bench3 выбран объём **первые 3 поездки**: **1 ч 03 мин**, 7 сегментов. Этого достаточно, чтобы на YouTube появились главы (нужно минимум 3).

Полный текущий проход без лимита: Normal 7.46 ч + Event 1.98 ч.

## Что сейчас работает

Одновременно крутятся два worker и два ffmpeg с карты:

- `20261229T234904Z`: worker pid 53650, ffmpeg пишет `normal_01_seg_004.part.mp4` (уже готовы seg 001–003)
- `20261230T001248Z`: worker pid 67669, ffmpeg пишет `normal_01_seg_001.part.mp4`

На обоих проходах уже лежит `.stop`, но worker проверяет стоп только между сегментами, поэтому текущий ffmpeg доигрывает сегмент. Параллельно карта читается двумя encode.

Дополнительный блокер: [`pull_ff_only`](scripts/autopilot/registry.py) делает `git pull --ff-only` без `origin main`. В `FETCH_HEAD` две одинаковые строки `main`, из‑за этого worker пишет `Cannot fast-forward to multiple branches`.

## Решение

Профиль `fast`, доступ `private`, имя прохода `bench3`. После успеха клипы трёх поездок уходят в реестр, каталог прохода удаляется как в обычном цикле. Результат смотрим по private-ссылкам YouTube.

CLI сейчас всегда планирует всю неопубликованную карту. Нужен короткий лимит, иначе bench3 снова возьмёт 7.46 ч.

```mermaid
flowchart LR
  StopNow[stop_two_workers] --> FixPull[fix_registry_pull]
  FixPull --> PlanLimit[plan_bench3_3trips]
  PlanLimit --> Encode[encode_7_segments]
  Encode --> Concat[concat_copy]
  Concat --> Upload[youtube_private]
  Upload --> Registry[registry_commit]
```

## Шаги

### 1. Остановить текущие процессы

- `autopilot_cli.py stop` для обоих pass_id.
- Если ffmpeg/worker не завершились за короткое ожидание текущего сегмента: завершить pid 53650, 67669 и их ffmpeg.
- Убедиться, что `pgrep` больше не видит `run-worker` и encode с `/Volumes/NO NAME`.
- Старые каталоги проходов не продолжать: у них полный план карты.

### 2. Починить pull реестра

В [`scripts/autopilot/registry.py`](scripts/autopilot/registry.py) заменить голый `git pull --ff-only` на `git pull --ff-only origin main` (после fetch). Иначе `plan`/`run` снова упадут на реестре.

### 3. Лимит поездок для тестового прохода

- [`scripts/autopilot/planner.py`](scripts/autopilot/planner.py): после фильтра реестра оставить только первые N Normal-поездок и их слоты; Event/Parking не включать, если режим не запрошен.
- [`scripts/autopilot/runner.py`](scripts/autopilot/runner.py) и [`scripts/autopilot_cli.py`](scripts/autopilot_cli.py): флаги `--modes Normal` и `--max-trips 3`, плюс `--pass-id bench3`.
- Перед `spawn_worker` не стартовать второй worker, пока жив другой `run-worker`.
- Короткий тест планировщика: на тех же слотах `--max-trips 3` даёт одну публикацию Normal, 3 главы, без Event.

### 4. Запуск bench3

```bash
python3 scripts/autopilot_cli.py check
python3 scripts/autopilot_cli.py plan --pass-id bench3 --profile fast --privacy private --modes Normal --max-trips 3
python3 scripts/autopilot_cli.py run --pass-id bench3
```

Ожидаемый манифест: одна публикация Normal, ~1.06 ч, 7 сегментов, 3 главы. Encode порядка часа при одном ffmpeg (на прошлом проходе сегмент ~9 мин кодировался примерно 4 мин).

### 5. Проверка результата

- Дождаться upload и записи в реестр.
- Вернуть private URL, title, длительность, главы, video id.
- Подтвердить, что клипы трёх поездок появились в [`autopilot-clip-registry`](/Users/cuthbert/work/cursor/autopilot-clip-registry).
- Веб-панель на `:8794` можно оставить; текущий недоделанный UI не расширяем в этом прогоне.

Не входит: операторская панель из соседнего плана, Event/Parking, полный проход карты.