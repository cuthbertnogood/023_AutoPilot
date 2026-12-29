# Context Map

## Contexts

- [AutoPilot (видео)](./DESCRIPTION.md) — клип → поездка → дуо → публикация на YouTube; термины и иерархия
- [Выгрузка Kingston → iCloud](./CONTEXT.md) — BACKUP, заливка в iCloud, зеркало Яндекса (отдельно от YouTube)

## Relationships

- Общая архитектура и целевой процесс: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Тяжёлые mp4 — [`paths.json`](paths.json) / [ADR 0014](docs/adr/0014-media-root-from-paths-config.md); проходы — `passes/<pass_id>/`
- **Реестр клипов** — приватный git ([ADR 0010](docs/adr/0010-clip-registry-private-github.md)); YouTube — [ADR 0011](docs/adr/0011-youtube-three-publications-per-pass.md); поездки Normal — [ADR 0012](docs/adr/0012-normal-trip-by-time-gap.md); сборка дуо — [ADR 0013](docs/adr/0013-aligned-segmented-dual.md)
- Снимок выгрузки iCloud — другой приватный репозиторий ([`docs/adr/0004-icloud-offload-status-repo.md`](docs/adr/0004-icloud-offload-status-repo.md))