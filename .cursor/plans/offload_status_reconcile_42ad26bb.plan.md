---
name: Offload status reconcile
overview: Устранить рассинхрон «фаза/сообщение» и «карточки томов» на веб-дашборде и в API через единый reconcile при сборке status.json, точечные переходы phase в воркере и регрессионные тесты; зафиксировать термины в CONTEXT.md и ADR (grill-with-docs).
todos:
  - id: domain-docs
    content: "CONTEXT.md: фаза / карточка тома / устаревшая фаза; ADR reconcile-at-publish"
    status: completed
  - id: reconcile-module
    content: scripts/icloud_offload_status.py + вызов из _build_status с thread hints
    status: completed
  - id: controller-transitions
    content: set_phase(scanning) в _wait_for_ssd_loop и _run_scan; gates start_copy/read_status на published phase
    status: completed
  - id: ui-effective-phase
    content: "index.html: effectivePhase, staleWaitingSsd, volWarn, кнопки busy"
    status: completed
  - id: tests-reconcile
    content: tests/test_offload_status_reconcile.py + runbook note
    status: completed
isProject: false
---

# Согласование статусов offload (phase ↔ тома)

## Диагноз (grilling / domain-modeling)

В [`scripts/icloud_offload_work.py`](scripts/icloud_offload_work.py) в `_build_status()` поле **`volumes`** каждый раз строится заново через `volume_mount_status()` (живая проверка `ismount` + `os.scandir`), а **`phase` / `message`** — это внутреннее состояние контроллера, обновляемое только через `set_phase()`.

```mermaid
flowchart LR
  subgraph live [Каждый flush]
    V[volume_mount_status]
  end
  subgraph sticky [До set_phase]
    P["_phase / _message"]
  end
  V --> statusJSON[status.json]
  P --> statusJSON
```

Типичный разрыв (ваш кейс): [`_wait_for_ssd_loop`](scripts/icloud_offload_work.py) ставит `waiting_ssd` + «подключите Kingston…», видит тома, вызывает `ensure_all_readonly` и `_start_scan_thread()`, но **не меняет phase** до входа в `_run_scan()` → `_ensure_mounts()` (повторная подготовка, долго). Пользователь видит красный `volWarn` ([`index.html` L1294–1297](Output/iCloudOffload/index.html)), хотя справа тома зелёные.

UI уже лечит **устаревший `error`** при живых томах (`staleUnmount`, `staleRo` в `render()`), но **не** `waiting_ssd`. API тоже страдает: [`start_copy`](scripts/icloud_offload_work.py) отклоняет старт при `phase == "waiting_ssd"`, даже если тома смонтированы.

**Ubiquitous language** (добавить в [`CONTEXT.md`](CONTEXT.md)):

| Термин | Смысл |
|--------|--------|
| **Фаза выгрузки** | Что делает контроллер сейчас (скан, копирование, жду том…). |
| **Карточка тома** | Снимок физического монтирования Kingston-тома в этот flush. |
| **Устаревшая фаза** | `phase`/`message` не соответствуют карточкам томов и/или живым потокам (`icloud-scan`, `icloud-wait-ssd`, worker). |

Инвариант (цель): **нельзя публиковать** `waiting_ssd` с текстом «подключите SSD», если оба тома `mounted: true` и идёт подготовка/скан; нельзя блокировать API по устаревшей фазе.

**ADR** (новый файл в [`docs/adr/`](docs/adr/)): reconcile при публикации снимка статуса (почему не только правки UI: один источник правды для веба, `curl /api/status`, publish-hook, тесты).

---

## Архитектура решения

```mermaid
flowchart TB
  internal["_phase / threads"]
  vols[volume_mount_status]
  reconcile[reconcile_offload_snapshot]
  internal --> reconcile
  vols --> reconcile
  reconcile --> published[phase message hints in status.json]
  published --> UI[index.html]
  published --> API[start_copy scan gates]
```

1. **Чистая функция** `reconcile_offload_snapshot(...)` в новом модуле [`scripts/icloud_offload_status.py`](scripts/icloud_offload_status.py) (или рядом с publish): на вход — черновик status + опциональные **hints** (`scan_alive`, `wait_ssd_alive`, `copy_alive`). На выход — скорректированные `phase`, `message`, опционально `phase_raw` / `status_hints` для отладки.

2. **Правила reconcile** (покрыть тестами, порядок важен):

| Условие | Публикуемая фаза / сообщение |
|---------|------------------------------|
| `phase==waiting_ssd`, `scan_alive` | `scanning`, «подготовка/сканирование…» (если `scan` пуст — «подготовка томов») |
| `phase==waiting_ssd`, оба тома `mounted`, `wait_ssd_alive` | `scanning`, «подготовка томов (read-only)…» |
| `phase==waiting_ssd`, оба `mounted`, потоков нет, `ready_for_copy` | `idle`, «готово к копированию» |
| `phase==waiting_ssd`, оба `mounted`, есть устаревшее «подключите»/«жду подключения» | не `waiting_ssd`; сообщение снять или заменить на нейтральное (как в narrative-карточке) |
| `phase==error` + тома смонтированы + паттерны как у `staleRo` / `staleUnmount` | согласовать с логикой UI (те же regex), опубликовать смягчённый `message`; фазу для API — `idle`/`paused` где уместно |
| `phase==waiting_ssd` и **нет** смонтированных томов | без изменений (реально ждём USB) |

3. **Контроллер**: в конце `_build_status()` собирать hints под lock (`_scan_thread`, `_wait_thread`, `_worker`) и вызывать reconcile. В **`read_status()`**, **`start_copy`**, и других gate’ах использовать **опубликованную** фазу (результат `_build_status()` / helper `_published_phase()`), а не сырой `self._phase`.

4. **Переходы у источника** (узкий diff, чтобы реже полагаться на reconcile):

   - В [`_wait_for_ssd_loop`](scripts/icloud_offload_work.py): сразу после `if present:` → `set_phase("scanning", "подготовка томов перед сканированием")` **до** `ensure_all_readonly`.
   - В начале [`_run_scan`](scripts/icloud_offload_work.py): если phase ещё `waiting_ssd`, немедленно `set_phase("scanning", …)` перед `_ensure_mounts`.

5. **Публикация в git** ([`scripts/icloud_status_publish.py`](scripts/icloud_status_publish.py)): использовать уже reconciled `phase` из snapshot (без второй логики).

---

## UI ([`Output/iCloudOffload/index.html`](Output/iCloudOffload/index.html))

Defense in depth (на случай старого `status.json` или кэша):

- Обобщить `staleUnmount` / `staleRo` → helper `effectivePhase(st)`; добавить **`staleWaitingSsd`**: `phase===waiting_ssd` && `mountedNames(st).length >= 2` → заголовок «Подготовка / сканирование», message как в левой карточке, **скрыть** красный `volWarn` «Подключите Kingston…».
- `volWarn`: показывать «подключите» только если `waiting_ssd` **и** не все нужные тома `mounted`.
- Кнопки: `busy` / `btnScan` учитывать `effectivePhase`, не сырой `st.phase` (уже частично есть для upload-after-copy).

---

## Тесты (чтобы не повторялось)

Новый [`tests/test_offload_status_reconcile.py`](tests/test_offload_status_reconcile.py):

- Табличные кейсы для `reconcile_offload_snapshot` (waiting_ssd + mounted + scan_alive; error + staleRo; реальный waiting без томов).
- Опционально: лёгкий тест контроллера с monkeypatch томов/потоков — `read_status()["phase"] != "waiting_ssd"` при mounted + scan_alive.

Прогон: `pytest tests/test_offload_status_reconcile.py tests/test_volume_status.py`.

---

## Документация (grill-with-docs)

- [`CONTEXT.md`](CONTEXT.md): три термина выше + одна строка про инвариант публикуемого снимка.
- [`docs/adr/000N-offload-status-reconcile.md`](docs/adr/): решение reconcile-at-publish vs «только UI»; отказ от дублирования regex в трёх местах.
- [`docs/icloud-offload-repair-runbook.md`](docs/icloud-offload-repair-runbook.md): короткая строка — если `volumes.*.mounted` true, а баннер «подключите», смотреть `phase` после обновления / перезапуск UI; различать **карточку тома** и **фазу**.

---

## Проверка вручную (после реализации)

1. Тома подключены → `python3 scripts/icloud_offload.py --restart --open`.
2. В первые секунды: фаза **не** `waiting_ssd` с «подключите»; `curl -s http://127.0.0.1:8792/api/status | jq .phase,.message,.volumes`.
3. Отключить один том на время копирования → снова честный `waiting_ssd` + `volWarn`.
4. Сценарий stale error (если воспроизводим) — смягчённый заголовок на вебе и рабочий «Начать» после reconcile.