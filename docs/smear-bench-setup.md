# Smear — установка и тестовый прогон бенча

Инструкция для проверки гипотезы: ускоряет ли smear склейку `Normal` клипов 70mai (`-c copy`) по сравнению с ffmpeg.

Файлы:
- Бенч: `scripts/bench_smear_vs_ffmpeg.py`
- Оценка: `docs/smear-evaluation.md`

## 1. Проверить платформу

smear поддерживает только:
- **macOS Apple Silicon** (macOS 15+)
- **Linux x86-64** с AVX2 и glibc ≥ 2.34

На Intel Mac (MacBook Air 2018 и подобные) **не запустится**.

```bash
uname -m
# arm64 / aarch64 → Apple Silicon или ARM Linux
# x86_64 → Intel/AMD
```

Если `x86_64` на Mac — переходи на Linux-машину / VPS.

## 2. Установить smear

### macOS Apple Silicon (Homebrew)

```bash
brew tap alecharmon/smear https://github.com/alecharmon/smear.git
brew install alecharmon/smear/smear
```

Проверка:

```bash
which smear
smear -version 2>&1 | head -5
```

### Linux (x86-64)

Вариант A — Homebrew (если установлен):

```bash
brew tap alecharmon/smear https://github.com/alecharmon/smear.git
brew install alecharmon/smear/smear
```

Вариант B — из релиза (без Homebrew):

1. Скачай tarball с [Releases](https://github.com/alecharmon/smear/releases).
2. Распакуй и запусти `install.sh` (по умолчанию в `~/.local`).

```bash
# пример
curl -L -o smear.tar.gz https://github.com/alecharmon/smear/releases/latest/download/smear-linux-x86_64.tar.gz
tar -xzf smear.tar.gz
cd smear-* && ./install.sh
export PATH="$HOME/.local/bin:$PATH"
```

Проверка:

```bash
which smear
smear -version 2>&1 | head -5
```

### Fallback

Убедись, что обычный `ffmpeg` и `ffprobe` тоже есть в PATH — smear их использует как fallback.

```bash
ffmpeg -version | head -1
ffprobe -version | head -1
```

## 3. Проверить, что smear живой

На любом коротком клипе:

```bash
SMEAR_SAY=1 smear -ss 5 -i /path/to/any.mp4 -t 5 -c copy /tmp/test_clip.mp4
```

В stderr должно быть что-то вроде `done by smear` или `ffmpeg does it`.  
Если команда падает — smear не установлен или не в PATH.

## 4. Подготовить данные для бенча

Бенч ожидает структуру карты 70mai (как обычный пайплайн):

- Смонтированная карта или копия в папку с путями вроде `/Volumes/NO NAME/Normal/Front/` и `.../Back/`
- Или укажи `--mount /path/to/card_root`

Минимально для теста: 5–10 клипов одной камеры в одном contiguous run.

## 5. Запустить тестовый бенч

Из корня репозитория:

```bash
# Короткий тест — 10 клипов самого длинного Front-run
python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1 --limit 10

# Если карта смонтирована не в /Volumes/NO NAME
python3 scripts/bench_smear_vs_ffmpeg.py --mount /path/to/card --camera Front --run 1 --limit 10
```

Что будет:
1. Скрипт найдёт contiguous run и стейджит клипы в `Output/Bench/smear_<stamp>/stage/`
2. Запустит `ffmpeg -c copy` и `smear -c copy`
3. Напечатает время, MB/s и routing (`native` / `ffmpeg_fallback`)
4. Сохранит `Output/Bench/smear_<stamp>/results.json`

## 6. Посмотреть результат

```bash
# Последний прогон
ls -lt Output/Bench/ | head -5
cat Output/Bench/smear_*/results.json | head -40
```

Интересно:
- `speedup` — во сколько раз smear быстрее ffmpeg
- `tools.smear.routing` — `native` или `ffmpeg_fallback`
- `tools.*.seconds` и `MB_s`

## 7. Полный прогон (после успешного короткого)

```bash
python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1
```

## Проблемы

| Симптом | Что делать |
|---------|-------------|
| `smear: command not found` | Проверь `which smear` и PATH |
| `no clips` / `mount not found` | Укажи `--mount` на корень карты |
| routing = `ffmpeg_fallback` | Нормально для свежего проекта; скорость будет как у ffmpeg |
| Падает на Apple Silicon | Проверь macOS ≥ 15 |
| На Intel Mac | smear не поддерживается |

## Ссылки

- https://github.com/alecharmon/smear
- https://github.com/alecharmon/smear/tree/main/docs
