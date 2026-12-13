---
name: GitHub public push
overview: Инициализировать git, добавить `.gitignore` без секретов и медиа, создать public-репозиторий `cuthbertnogood/023_AutoPilot` через `gh` и запушить `main`.
todos:
  - id: gitignore
    content: Добавить .gitignore (секреты, .specstory, mp4, work dirs, __pycache__, .DS_Store)
    status: completed
  - id: git-init-commit
    content: git init, staged check без секретов/медиа, первый коммит на main
    status: completed
  - id: gh-create-push
    content: gh repo create --public --source=. --remote=origin --push; отдать URL
    status: completed
isProject: false
---

# Public GitHub: 023_AutoPilot

## Решения

- Owner/name: **`cuthbertnogood/023_AutoPilot`**
- Visibility: **public**
- Default branch: **`main`**
- Исключаем из git: skill с паролем 4PDA, `.specstory/`, видео/`Output` heavy, `__pycache__`, `.DS_Store`

## Что сделать

1. Добавить [`.gitignore`](.gitignore) (файла сейчас нет):

```gitignore
.DS_Store
__pycache__/
*.py[cod]
.specstory/
.cursor/skills/4pda-login/
Output/**/*.mp4
Output/**/*.MP4
*.mp4
*.MP4
Input/Bench/work/
Output/Bench/work/
```

Тяжёлые trip/dual уже на `/Volumes/K-DATA-2/AutoPilot` (вне дерева) — в репо не попадают. Локальный `Output/smoke_front_run7.mp4` (~305 MB) игнорируем явно.

2. `git init` → `git add` (проверить `git status`: нет `4pda-login`, нет `.specstory`, нет `*.mp4`) → первый коммит с README/скриптами/доками/`Input` (фото/инвентарь ок) / `.cursor` rules+plans+hooks (без skill с секретом).

3. Создать remote и push:

```bash
gh repo create 023_AutoPilot --public --source=. --remote=origin --push
```

(если `gh` потребует отдельно: `git branch -M main` до push).

4. Вернуть URL: `https://github.com/cuthbertnogood/023_AutoPilot`.

## Не трогаем

- Не коммитим и не правим plaintext-пароль в skill (skill просто вне git).
- Не пушим медиа с K-DATA-2.
- Не меняем git config.