---
name: AutoPilot operator web
overview: "Наполнить веб-панель AutoPilot операторским статусом прохода по образцу удобных блоков старого 70mai: «Сейчас», этапы, текущий сегмент, прогресс, ETA и живой лог. Текущий encode не останавливаем."
todos:
  - id: live-snapshot
    content: Собирать /api/status из свежего manifest.json, .part.mp4, pid и worker.log; не отдавать upload session URL
    status: completed
  - id: worker-progress
    content: Писать progress/лог в runner, ffmpeg -progress в encode.py, on_progress в upload; status.json обновлять вместе с manifest
    status: completed
  - id: operator-html
    content: "Сверстать операторскую панель: Сейчас, этапы, сетка сегментов, таблица, лог, опрос 1 с, кнопка Продолжить"
    status: completed
  - id: tests-browser
    content: Тесты снимка и progress; перезапустить только web и проверить панель на текущем проходе в браузере
    status: completed
isProject: false
---

# Операторская веб-панель AutoPilot

## Что видно сейчас

На [http://127.0.0.1:8794/autopilot.html](http://127.0.0.1:8794/autopilot.html) идёт проход `20261229T234904Z`: Normal 7h 26m, **3/53** сегмента, ffmpeg пишет `normal_01_seg_004.part.mp4`. Страница показывает окружение, `phase running`, таблицу и сырой JSON. Нет текущего файла, этапа concat/upload, процента, ETA и лога.

Два пробела в данных:

- [`scripts/autopilot/runner.py`](scripts/autopilot/runner.py) пишет [`status.json`](scripts/autopilot/runner.py) только на старте; дальше обновляется лишь `manifest.json`. Поле `progress` в манифесте есть и пустое.
- [`scripts/static/autopilot.html`](scripts/static/autopilot.html) опрашивает `/api/status` раз в 5 с и не показывает `title`, размер, главы. [`worker.log`](scripts/autopilot/runner.py) пустой: worker почти ничего не печатает.
- Encode в [`scripts/autopilot/encode.py`](scripts/autopilot/encode.py) ждёт ffmpeg целиком, без `-progress`. Upload уже умеет `on_progress`, но [`run_pass`](scripts/autopilot/runner.py) его не передаёт.

Исходный план сборки уже требовал размер, главы, resume и прогресс по этапам — это не доехало до UI.

## Что взять из старого 70mai

Полезное в старом дашборде (`70mai_project/lib/autopilot_web.py`):

- блок **«Сейчас»**: активный этап, текущий файл, прошло, скорость, ETA;
- отдельные панели encode и upload с полосой `%`;
- сетка квадратов «готово / сейчас / очередь»;
- живой лог и признак зависания;
- опрос статуса ~1 с;
- карточки окружения и таблица роликов с понятным статусом.

Не переносим copy/merge, карту клипов SD, импорт по кнопке, Part/резерв и «Проблемы / узкие места»: в новой схеме карта только читается, дуо кодируется сегментами ~10 мин, публикаций до трёх за проход. Снимок карты уже есть в [`Input/Info/sd_map.html`](Input/Info/sd_map.html).

Цепочка на панели: **encode → concat → upload → реестр**.

```mermaid
flowchart LR
  Encode[encode_segment] --> Concat[concat_copy]
  Concat --> Upload[youtube_put]
  Upload --> Registry[registry_commit]
```

## Живой статус без остановки текущего прохода

Сейчас worker уже крутится. Панель должна стать полезной после перезапуска только веб-сервера.

В [`scripts/autopilot/web.py`](scripts/autopilot/web.py) собирать снимок так:

- публикации и `segments_done` брать из более свежего `manifest.json`, не из застывшего `status.json`;
- текущий сегмент выводить по файлам: последний `done` + существующий `segments/*.part.mp4`;
- живость: pid из `.pass.lock` / `worker.pid`, рост `.part.mp4`, возраст `manifest.json`;
- хвост `worker.log` отдавать отдельно, без upload session URL.

После каждого `write_manifest` worker тоже обновляет `status.json`, чтобы CLI `status` не врал. Это заработает на следующих сегментах только после resume worker; до этого UI опирается на диск.

Текущий ffmpeg **не** останавливать и **не** резюмировать без отдельной команды.

## Что пишет worker дальше

В [`runner.py`](scripts/autopilot/runner.py) заполнять `manifest.progress` и печатать короткие строки в stdout/`worker.log`:

- `stage`: `encode` | `concat` | `upload` | `registry`;
- режим, индекс публикации, `segment_id`, номер сегмента;
- `pct`, `elapsed_s`, `eta_s`, скорость;
- для upload: байты, `%`, MB/s;
- `updated_at`.

[`encode.py`](scripts/autopilot/encode.py): ffmpeg `-progress` и колбэк раз в ~1 с; `%` = `out_time / duration_s`. Ошибка по-прежнему из stderr.

[`youtube.py`](scripts/autopilot/youtube.py): прокинуть `on_progress(pct, offset, size)` в runner.

`write_status` сохраняет pid worker и свежий `progress`. Session URL в API/HTML не попадают.

## Страница

Один экран [`scripts/static/autopilot.html`](scripts/static/autopilot.html), визуально ближе к bench/sd_map этого репо, чем к старому 70mai.

- Карточки: SD, media free, registry, YouTube, phase, worker pid, возраст статуса; если статус старше ~2 мин при живом encode — пометка, что возможно зависло.
- Конвейер **«Сейчас»**: encode → concat → upload → реестр, маркеры активно / готово / ждёт.
- Панель этапа: публикация и title, сегмент `k/n`, полоса `%`, прошло, ETA; на upload — MB и MB/s.
- Сетка сегментов текущей публикации: готов / кодируется / очередь.
- Таблица: title, режим, длительность, размер, число глав, сегменты, upload, ссылка YouTube.
- Кнопки: План, Запуск, Стоп, Продолжить (`resume`).
- Живой лог вместо сырого JSON; JSON можно спрятать в свёртку.
- Опрос `/api/status` раз в 1 с.

Профиль/privacy текущего прохода показывать из манифеста: селекты относятся к следующему плану.

## Проверка

- Тесты снимка: свежий manifest побеждает старый `status.json`; текущий сегмент находится по `.part.mp4`; session URL нет в `/api/status`.
- Тест разбора ffmpeg progress на короткой строке `out_time_ms`.
- Перезапустить только web, открыть панель в браузере на текущем проходе: должны быть видны Normal, текущий сегмент, рост файла, 3/53 и живой pid. Encode не трогать.
- README: одна короткая фраза, что панель показывает этап и прогресс.