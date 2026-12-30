---
name: Prod harvest status
overview: Перевести боевой проход на съём с SD по итогам Bench5, ввести явные статусы с окном «карту можно извлечь», затем полностью прогнать Normal trip 4 и залить публикацию на YouTube.
todos:
  - id: harvest-status
    content: Съём SD→Data spill→Kingston в боевом runner; encode с harvested-путей, не с живой карты
    status: completed
  - id: status-ui
    content: Поле status, этапы harvest/drain, модальное окно и macOS-уведомление при card_ejectable
    status: completed
  - id: plan-limits
    content: "plan/web: --modes Normal и --max-trips 1; resume без SD после съёма"
    status: completed
  - id: tests-adr
    content: Тесты съёма/статуса; ADR 0015; обновить DESCRIPTION/README/ARCHITECTURE/BACKLOG
    status: completed
  - id: run-trip4-yt
    content: "Полный прогон Normal trip 4: съём, encode, private YouTube, реестр"
    status: completed
isProject: false
---

# Боевой съём, статусы и прогон trip 4

## Что меняем

Сейчас [`scripts/autopilot/runner.py`](scripts/autopilot/runner.py) кодирует прямо с `/Volumes/NO NAME` (`input_source="sd"`). Карта занята весь encode. Bench5: spill C освободил карту за **131 с** на trip 4; encode с Kingston дал **2.11×** против **3.82×** из кэша Data.

Боевой путь:

```mermaid
flowchart LR
  SD[SD_card]
  Buf[Data_spill]
  King[Kingston_originals]
  Enc[Encode_duo]
  YT[YouTube]
  SD -->|"copy"| Buf
  Buf -->|"drain"| King
  Buf -->|"encode_if_still_here"| Enc
  King -->|"encode_after_drain"| Enc
  Enc --> YT
```

- Снимаем только клипы текущего плана: SD → буфер `~/Library/Caches/023_AutoPilot/autopilot/<pass_id>/spill/`, drain на Kingston `{media_root}/passes/<pass_id>/originals/`.
- Резерв Data **25 GiB**; потолок буфера = свободно минус резерв. На trip 4 (~15 GiB) паузы SD не будет. На полной карте SD ждёт drain.
- **Карту можно извлечь**, когда все нужные клипы скопированы с SD (drain может ещё идти).
- Encode **не с живой карты**: файл из буфера Data, если он ещё там; иначе с Kingston. Кодек не менять: `h264_videotoolbox`, профиль **fast**.
- После съёма worker не требует смонтированную SD (resume тоже).
- YouTube и реестр — как сейчас, после concat.

Прогон: **Normal, `--max-trips 1`** = неопубликованная **trip 4** (~50.6 мин, 6 сегментов) — тот же материал, что Bench5. Event/Parking в этот проход не входят. Privacy **private** (ADR 0011). Happ не трогать.

## Статусы

Ввести термин **статус прохода** в [`DESCRIPTION.md`](DESCRIPTION.md): одно поле `status` в `status.json` / `/api/status`, не путать с `phase` манифеста (`planned|running|done|stopped`).

Цепочка:

- `planned` — план готов, карта ещё нужна
- `harvest` — копируем клипы с SD
- `card_ejectable` — карту можно извлечь (всплывающее окно)
- `drain` — догон копий на Kingston (может идти вместе с encode)
- `encode` → `concat` → `upload` → `registry`
- `done` / `stopped`

[`PIPELINE_STAGES`](scripts/autopilot/status_snapshot.py) расширить: `harvest`, `drain` перед encode. На панели [`scripts/static/autopilot.html`](scripts/static/autopilot.html) — текущий статус, прогресс съёма, плашка карты.

Когда `card_ejectable` впервые становится true: модальное окно на панели («Карту можно извлечь») и системное уведомление macOS. Encode не ждёт физического извлечения.

## Код

- Новый модуль съёма в [`scripts/autopilot/`](scripts/autopilot/) по образцу `harvest_spill` из [`scripts/bench5_pipeline.py`](scripts/bench5_pipeline.py) (lock/`status.json`, пауза буфера, remap путей). Bench5 CLI не ломать.
- [`runner.py`](scripts/autopilot/runner.py): harvest в начале `run_pass`; слоты с harvested-путей; `input_source` = `data` или `kingston`.
- План: проверка места на Data; CLI/web `--max-trips` и `--modes` для этого прогона ([`web.py`](scripts/autopilot/web.py) сейчас планирует все режимы без лимита поездок).
- Тесты: remap, `card_ejectable`, resume без SD, снимок статуса.
- Короткий ADR `docs/adr/0015-sd-harvest-before-encode.md`. README/ARCHITECTURE/BACKLOG — один раз в конце.

## Реальный прогон

После кода и тестов, при смонтированных SD и Kingston:

1. `autopilot_cli.py check`, `plan --profile fast --privacy private --modes Normal --max-trips 1`
2. Поднять панель `:8794`, `run`
3. Дождаться окна «карту можно извлечь»; дальше encode/concat/upload без карты, если её уже вынули
4. Успех: YouTube video id, клипы trip 4 в реестре, spill очищен

Оценка стены: съём ~2 мин, encode ~15–25 мин, concat, upload ~3 GiB. Карту физически вынимает оператор после окна.

## Вне этого прохода

Полная карта (~160 GiB), Event/Parking, смена кодека.