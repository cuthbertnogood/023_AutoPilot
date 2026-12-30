# Bench4 — узкое место пайплайна (внутренний кэш)

Записано: 2026-12-30T10:08:47Z  
Поездка: **trip 4**, 3038 с (~50.6 мин), 6 сегментов, без YouTube/реестра.

## Итог

**Узкое место bench3 (~1.63×) — не граф VideoToolbox и не «короткий минутный bench».** На той же поездке 4, один worker, профиль **fast**:

| Этап | Wall | Примечание |
|---|---:|---|
| Stage SD → внутренний кэш | 137 с | 114 MB/s, 102 файла, ~16 GB |
| Encode сегментов (кэш) | ~20 мин | **средний 3.82×** realtime |
| Concat `-c copy` | 3.4 с | 3.1 GB дуо |

**Сегмент `normal_01_seg_001` (~10 мин, 20×`-i`):** SD **3.85×**, кэш **3.76×** — разница ~2%, не объясняет bench3.

**Чтение:** linear read Front-клипа SD **121 MB/s**, из кэша **~2946 MB/s** (page cache). Decode HEVC 60 с: SD **5.7×**, кэш **5.5×** realtime.

## Вывод для прода

1. **Внутренний stage клипов** перед encode (как bench4) даёт тот же порядок скорости encode (~3.8×), что и минутный bench; цена — **~16 GB / поездка** и ~2 мин копирования на поездку 4.
2. **bench3 1.63×** совпадает по wall с `encode done … in Ns` при **параллельных worker/ffmpeg с карты** и записи сегментов на Kingston; bench4 не воспроизводил эту конкуренцию.
3. **Concat и запись Kingston** не держат encode (3.1 GB за 3.4 с concat).

**Рекомендация:** не менять кодек; для боевого прохода — **один worker**, рассмотреть **stage во внутренний кэш** (ADR отдельно) и повторный замер на полном проходе без второго ffmpeg.

## Сравнение

| Источник | realtime× |
|---|---:|
| bench3 (3 поездки, prod path) | 1.63 |
| минутный duo bench | 3.90 |
| bench4 trip 4, encode из кэша | 3.82 |

Артефакты: `results_latest.json`, `bench4_run.log`, `host_encode_latest.svg`; копия на Kingston: `/Volumes/kingston-cuthbert/AutoPilot/bench4/`.  
Дашборд: `python3 scripts/bench4_web.py --ensure --open` → http://127.0.0.1:8795/bench4.html