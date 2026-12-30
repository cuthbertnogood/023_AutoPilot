# Бэклог

Открытые задачи, которые ещё не взяты в работу. Термины видео — [`DESCRIPTION.md`](DESCRIPTION.md).

## Encode дуо: прод-проход быстрее realtime

**Статус:** частично закрыто (bench4, 30 дек 2026)  
**Источник:** `bench3` (~1.63×) vs **bench4** (trip 4, внутренний кэш, ~3.82×) — см. [`Output/Bench4/LATEST.md`](Output/Bench4/LATEST.md).

Остаётся: внедрить stage в боевой проход (или гарантировать один worker) и подтвердить на полной карте.

### Итог bench3

Первые 3 Normal-поездки, профиль **fast** (8 Mbit/s), `h264_videotoolbox`, `-allow_sw 0`. Публикация **3806.5 с** (~1 ч 03 мин), 7 сегментов.

| Сегмент | Длина видео, с | Encode, с | realtime× |
|---|---:|---:|---:|
| `normal_01_seg_001` | 600.0 | 368 | 1.63 |
| `normal_01_seg_002` | 461.3 | 279 | 1.65 |
| `normal_01_seg_003` | 540.0 | 233 | 2.32 |
| `normal_01_seg_004` | 560.4 | 357 | 1.57 |
| `normal_01_seg_005` | 600.0 | 422 | 1.42 |
| `normal_01_seg_006` | 559.0 | 306 | 1.83 |
| `normal_01_seg_007` | 485.8 | 367 | 1.32 |
| **сумма encode** | **3806.5** | **2332** | **1.63** |

Источник времён encode: `{media}/passes/bench3/worker.log` (`encode done … in Ns`).

Стена прохода: план `00:27:27Z` (03:27 локально) → upload с `04:08:07` локально. Encode+concat ≈ **41 мин**. Дальше заливка `normal_pass_01.mp4` **3.62 GB** на ~2.8 MB/s — ещё порядка 20 мин. Итого **час видео ≈ час стены**. Для боевого прохода карты (Normal ~7.5 ч) это неприемлемо.

Минутный bench кодека давал **3.90×** на одной паре клипов ([`Output/Bench/duo_encoder.json`](Output/Bench/duo_encoder.json), [`ARCHITECTURE.md`](ARCHITECTURE.md)). Прод-сегмент ~10 мин с карты идёт в **1.3–2.3×**. Разрыв не объяснён.

### Что уже есть в логах

- `worker.log`: старт/финиш сегмента и секунды encode; concat; чанки YouTube.
- `status.json` / панель `:8794`: живой `%` и `elapsed_s` текущего этапа.
- ffmpeg в [`scripts/autopilot/encode.py`](scripts/autopilot/encode.py): `-loglevel error`, `-progress pipe:1`. Скорость (`speed=`, fps, drop) **не пишется**. stderr сохраняется только при ошибке (хвост 2000 символов).

### Сделано (bench4)

- Логи encode: `metrics` в [`scripts/autopilot/encode.py`](scripts/autopilot/encode.py), `encode stats` в `worker.log`, прогон [`scripts/bench4_pipeline.py`](scripts/bench4_pipeline.py).
- Узкое место bench3 — не VT/graph; вероятна **конкуренция за SD** и путь без stage. Stage ~114 MB/s, encode ~3.8× из кэша.

### Сделано (bench5, 30 дек 2026)

Прогон trip 4: A–D + encode с Kingston. Итог: [`Output/Bench5/LATEST.md`](Output/Bench5/LATEST.md).

- Time-to-eject: A 142 с (110 MB/s), B 491 с (32 MB/s), **C 131 с**, D 384 с (пауза SD 248 с при буфере 4 GiB).
- Encode с Kingston **2.11×** vs bench4 кэш **3.82×**.
- Для прода: spill (или stage поездки на Data), не copy SD→Kingston; карту отдавать после чтения SD; encode не с живой карты.

### Дальше

1. ADR/флаг: spill/stage Normal-клипов перед encode (резерв Data 25 GiB; потолок буфера на полной карте).
2. Жёстко один `run-worker` на хост (уже в runner — не дублировать руками).
3. Контрольный проход 1–2 поездок с spill в prod CLI; encode писать на Data или Kingston после drain, без конкуренции TLC.

Не входит: смена кодека, Event/Parking.
