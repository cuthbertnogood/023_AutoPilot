# Smear — оценка для AutoPilot

**Дата:** 2027-01-01  
**Источник:** [X post by @0xzouzou](https://x.com/0xzouzou/status/2138787287907655980) → [github.com/alecharmon/smear](https://github.com/alecharmon/smear)

## Что это

**smear** — open-source (MIT) media toolkit на языке **Blood**.  
FFmpeg-compatible CLI: те же аргументы для trim, remux, extract audio, thumbnails, encode.  
Если smear не умеет операцию native — автоматически передаёт её установленному FFmpeg.

### Заявленная производительность (Linux)

| Операция              | Ускорение |
|------------------------|----------|
| MP4 extract audio      | ~14.3×   |
| Trim 10 s              | ~13.9×   |
| WAV → AAC             | ~22.1×   |
| WebM → MP4 (copy)     | ~14.3×   |
| MOV → MKV (copy)      | ~13.4×   |
| Trim video (copy)      | ~13×     |

На Mac (Apple Silicon) цифры скромнее (~4.5–5× на простых операциях).  
Большие ускорения чаще всего на **stream-copy / remux**, не на полном re-encode.

## Подходит ли для 023_AutoPilot

| Этап пайплайна          | Подходит? | Комментарий |
|-------------------------|----------|-----------|
| **Шаг 1** — concat `Normal` clips → поездка (`-c copy`) | Да | Самая частая и объёмная операция. Именно здесь smear обещает самый большой выигрыш. |
| **Шаг 2** — dual-view (Front top + Back bottom) | Частично | Требует re-encode. Выигрыш скромнее, но fallback безопасен. |
| Bench (`bench_mp4_merge_vs_ffmpeg.py`) | Да | Можно добавить smear как третий вариант. |

## Ограничения

- **Платформы:** только **macOS Apple Silicon (macOS 15+)** и **Linux x86-64 + AVX2**.  
  На Intel Mac (MacBook Air 2018) **не запустится**.
- Проект очень свежий (появился ~30 декабря 2026). Blood — новый язык. Нужно тестировать на реальных файлах 70mai.
- Не все операции native. Fallback на FFmpeg обязателен.

## Бенчмарк для проверки гипотезы

Полная инструкция по установке и тестовому прогону: **[docs/smear-bench-setup.md](smear-bench-setup.md)**

Кратко:

```bash
# Короткий тест (10 клипов)
python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1 --limit 10

# Полный run
python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1
```

Скрипт:
- Стейджит клипы на локальный диск
- Запускает `ffmpeg -c copy` и `smear -c copy` на одном и том же списке
- Записывает время, throughput и **routing** (native / ffmpeg_fallback) через `SMEAR_SAY=1`
- Сохраняет `results.json`

## Рекомендация

1. **Попробовать на Linux** (VPS / Docker), где стоит медиа-корень или куда можно скопировать тестовые клипы.
2. В скриптах (особенно `scripts/concat_normal_run.py`) сделать переключатель:
   - `SMEAR_USE=best` / `SMEAR_SAY=1` — чтобы видеть, когда native, когда fallback.
3. Прогнать `scripts/bench_smear_vs_ffmpeg.py`.
4. На Intel Mac оставлять обычный ffmpeg.

## Быстрый старт (если будет подходящая платформа)

```bash
# Homebrew
brew tap alecharmon/smear https://github.com/alecharmon/smear.git
brew install alecharmon/smear/smear

# Проверить роутинг
SMEAR_SAY=1 smear -ss 10 -i input.mp4 -t 10 -c copy clip.mp4
```

## Ссылки

- Репозиторий: https://github.com/alecharmon/smear
- Документация: https://github.com/alecharmon/smear/tree/main/docs
- Бенч: `scripts/bench_smear_vs_ffmpeg.py`
- Установка и тестовый прогон: [docs/smear-bench-setup.md](smear-bench-setup.md)
