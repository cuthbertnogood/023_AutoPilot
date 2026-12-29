# Context Map

## Contexts

- [AutoPilot (видео)](./DESCRIPTION.md) — клип → поездка → дуо → публикация на YouTube; термины и иерархия
- [Выгрузка Kingston → iCloud](./CONTEXT.md) — BACKUP, заливка в iCloud, зеркало Яндекса (отдельно от YouTube)

## Relationships

- Общая архитектура и целевой процесс: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Тяжёлые mp4 — медиа-корень на Kingston; **реестр опубликованных клипов** — отдельный приватный git (см. [`docs/adr/0010-clip-registry-private-github.md`](docs/adr/0010-clip-registry-private-github.md))
- Снимок выгрузки iCloud — другой приватный репозиторий ([`docs/adr/0004-icloud-offload-status-repo.md`](docs/adr/0004-icloud-offload-status-repo.md))