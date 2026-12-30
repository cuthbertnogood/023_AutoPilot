# Съём с SD до encode, карта свободна после копирования

Боевой проход читал клипы с живой карты весь encode. Bench5: spill Data→Kingston освобождает карту за ~2 мин на поездку (~15 GiB); прямой copy на Kingston держит карту в 3.5 раза дольше. Encode с Kingston при записи TLC медленнее, чем с Data.

**Решение:** перед encode копировать клипы плана SD → spill на Data (`~/Library/Caches/023_AutoPilot/autopilot/<pass_id>/spill/`), фоновый drain на `{pass_dir}/originals/`. Резерв Data **25 GiB**; при нехватке места чтение SD ждёт drain. **Карту можно извлечь**, когда все нужные клипы скопированы с SD (drain и encode могут продолжаться). Encode берёт файл из spill, иначе с Kingston. Статус прохода (`harvest` / `card_ejectable` / `encode` / …) пишется в `status.json`; панель показывает модальное окно и macOS-уведомление. Resume после съёма не требует смонтированную SD.

**Considered:** encode с живой SD (bench3 ~1.6×, карта занята десятки минут); copy сразу на Kingston (time-to-eject упирается в ~40 MB/s); полный stage на Data (на полной карте ~160 GiB не влезает).

**Consequences:** worker один; spill очищается после drain; каталог прохода по-прежнему удаляется после push реестра. Полная карта и Event/Parking — тот же путь, без смены кодека.
