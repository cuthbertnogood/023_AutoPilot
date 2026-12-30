"""Private git clip registry."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from autopilot.constants import (
    CLIP_RE,
    REGISTRY_CATALOG_FILE,
    REGISTRY_GITHUB_URL,
    REGISTRY_INIT_MARKER,
    REGISTRY_MAP_FILE,
    REGISTRY_PUBLICATIONS_DIR,
)
from autopilot.io_util import atomic_write_json, read_json, safe_clip_name

GIT_TIMEOUT_SEC = 120.0


class RegistryError(RuntimeError):
    pass


@dataclass(frozen=True)
class ClipRecord:
    name: str
    mode: str
    camera: str
    video_id: str
    publication_id: str


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=check,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SEC,
        )
    except subprocess.CalledProcessError as exc:
        raise RegistryError(exc.stderr.strip() or exc.stdout.strip() or str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise RegistryError(f"git timed out: {args}") from exc


def registry_publications_dir(repo: Path) -> Path:
    return repo / REGISTRY_PUBLICATIONS_DIR


def is_initialized(repo: Path) -> bool:
    return (repo / REGISTRY_INIT_MARKER).is_file() and registry_publications_dir(repo).is_dir()


def ensure_clone(repo: Path) -> None:
    if not repo.is_dir():
        raise RegistryError(f"Registry clone missing: {repo}")
    if not (repo / ".git").is_dir():
        raise RegistryError(f"Not a git repository: {repo}")


def pull_ff_only(repo: Path) -> None:
    ensure_clone(repo)
    if not _has_remote(repo):
        return
    fetch = _run_git(repo, "fetch", "origin", check=False)
    if fetch.returncode != 0:
        raise RegistryError(
            f"Registry fetch failed: {fetch.stderr.strip() or fetch.stdout.strip()}"
        )
    upstream = _run_git(repo, "rev-parse", "--abbrev-ref", "@{u}", check=False)
    if upstream.returncode != 0:
        raise RegistryError("Registry clone has no upstream; git pull not possible")
    pull = _run_git(repo, "pull", "--ff-only", "origin", "main", check=False)
    if pull.returncode != 0:
        raise RegistryError(
            f"Registry pull failed: {pull.stderr.strip() or pull.stdout.strip()}"
        )


def has_unpushed_commits(repo: Path) -> bool:
    ensure_clone(repo)
    cp = _run_git(repo, "status", "--porcelain", "-b")
    for line in cp.stdout.splitlines():
        if line.startswith("## ") and "[" in line:
            if "ahead" in line:
                return True
    cp2 = _run_git(repo, "rev-list", "--count", "@{u}..HEAD", check=False)
    if cp2.returncode == 0 and cp2.stdout.strip() not in ("", "0"):
        return True
    return False


def init_registry(repo: Path) -> None:
    ensure_clone(repo)
    pub = registry_publications_dir(repo)
    pub.mkdir(parents=True, exist_ok=True)
    marker = repo / REGISTRY_INIT_MARKER
    if not marker.is_file():
        atomic_write_json(
            marker,
            {
                "schema": 1,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        _run_git(repo, "add", REGISTRY_INIT_MARKER, REGISTRY_PUBLICATIONS_DIR)
        _run_git(repo, "commit", "-m", "Initialize autopilot clip registry")
        push_pending(repo)


def load_published_clip_names(repo: Path) -> set[str]:
    ensure_clone(repo)
    names: set[str] = set()
    pub = registry_publications_dir(repo)
    if not pub.is_dir():
        return names
    for path in sorted(pub.glob("*.json")):
        try:
            doc = read_json(path)
        except (json.JSONDecodeError, OSError):
            continue
        for clip in doc.get("clips") or []:
            if isinstance(clip, dict) and clip.get("name"):
                names.add(safe_clip_name(str(clip["name"])))
            elif isinstance(clip, str):
                names.add(safe_clip_name(clip))
    return names


def publication_path(repo: Path, publication_id: str) -> Path:
    safe_id = publication_id.replace("/", "_").replace("..", "_")
    return registry_publications_dir(repo) / f"{safe_id}.json"


def _clip_start(name: str) -> datetime | None:
    m = CLIP_RE.match(safe_clip_name(name))
    if not m:
        return None
    return datetime.strptime(m.group("date") + m.group("time"), "%Y%m%d%H%M%S")


def _publication_span(doc: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    starts: list[datetime] = []
    for clip in doc.get("clips") or []:
        name = clip.get("name") if isinstance(clip, dict) else clip
        if not name:
            continue
        start = _clip_start(str(name))
        if start is not None:
            starts.append(start)
    if not starts:
        return None, None
    return min(starts), max(starts)


def _registry_by_video(repo: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    pub = registry_publications_dir(repo)
    if not pub.is_dir():
        return out
    for path in sorted(pub.glob("*.json")):
        try:
            doc = read_json(path)
        except (json.JSONDecodeError, OSError):
            continue
        vid = str(doc.get("video_id") or "")
        if vid:
            out[vid] = doc
    return out


def load_youtube_catalog(repo: Path) -> list[dict[str, Any]]:
    path = repo / REGISTRY_CATALOG_FILE
    if not path.is_file():
        return []
    try:
        doc = read_json(path)
    except (json.JSONDecodeError, OSError):
        return []
    videos = doc.get("videos") if isinstance(doc, dict) else None
    return [v for v in videos or [] if isinstance(v, dict) and v.get("video_id")]


def render_publication_map(repo: Path) -> str:
    registry = _registry_by_video(repo)
    catalog = load_youtube_catalog(repo)
    lines = [
        "# Карта публикаций AutoPilot",
        "",
        "Все ролики 70mai на YouTube и реестр клипов. У каждой строки есть обратная ссылка на видео.",
        "",
        f"Репозиторий: {REGISTRY_GITHUB_URL}",
        "",
    ]
    if catalog:
        lines.extend(
            [
                "## Все ролики на YouTube",
                "",
                "| Опубликовано | Длительность | Доступ | Видео | Название | Реестр |",
                "|---|---|---|---|---|---|",
            ]
        )
        for item in catalog:
            vid = str(item.get("video_id") or "")
            pub = registry.get(vid) or {}
            clips = len(pub.get("clips") or [])
            reg = f"`{pub.get('publication_id')}` ({clips})" if pub else "—"
            title = str(item.get("title") or "—").replace("|", "/")
            lines.append(
                f"| {item.get('published_at') or '—'} | {item.get('duration') or '—'} | "
                f"{item.get('privacy') or '—'} | [YouTube](https://youtu.be/{vid}) | "
                f"{title} | {reg} |"
            )
        lines.append("")
    rows: list[tuple[datetime, str]] = []
    for vid, doc in registry.items():
        start, last = _publication_span(doc)
        start_s = start.strftime("%Y-%m-%d %H:%M:%S") if start else "—"
        last_s = last.strftime("%Y-%m-%d %H:%M:%S") if last else "—"
        yt = f"[YouTube](https://youtu.be/{vid})" if vid else "—"
        sort_key = start or datetime.min
        rows.append(
            (
                sort_key,
                f"| {start_s} | {last_s} | {doc.get('mode') or '—'} | {yt} | "
                f"{len(doc.get('clips') or [])} | `{doc.get('publication_id') or '—'}` | "
                f"{doc.get('pass_id') or '—'} |",
            )
        )
    rows.sort(key=lambda item: item[0], reverse=True)
    lines.extend(
        [
            "## Реестр клипов",
            "",
            "| Начало записи | Последний клип | Режим | Видео | Клипов | Публикация | Проход |",
            "|---|---|---|---|---:|---|---|",
        ]
    )
    lines.extend(line for _, line in rows)
    if not rows:
        lines.append("| — | — | — | — | 0 | — | — |")
    lines.append("")
    return "\n".join(lines)


def write_publication_map(repo: Path) -> Path:
    path = repo / REGISTRY_MAP_FILE
    path.write_text(render_publication_map(repo), encoding="utf-8")
    return path


def commit_publication(repo: Path, doc: dict[str, Any]) -> None:
    ensure_clone(repo)
    if has_unpushed_commits(repo):
        push_pending(repo)
    pub_id = str(doc["publication_id"])
    path = publication_path(repo, pub_id)
    atomic_write_json(path, doc)
    map_path = write_publication_map(repo)
    _run_git(repo, "add", str(path.relative_to(repo)), str(map_path.relative_to(repo)))
    msg = f"Registry: {doc.get('mode', '?')} {pub_id} ({len(doc.get('clips') or [])} clips)"
    _run_git(repo, "commit", "-m", msg)
    push_pending(repo)


def _has_remote(repo: Path) -> bool:
    cp = _run_git(repo, "remote", check=False)
    return cp.returncode == 0 and bool(cp.stdout.strip())


def push_pending(repo: Path) -> None:
    ensure_clone(repo)
    if not _has_remote(repo):
        return
    if has_unpushed_commits(repo):
        _run_git(repo, "push", "origin", "HEAD")


def build_publication_doc(
    *,
    publication_id: str,
    pass_id: str,
    mode: str,
    video_id: str,
    clip_names: list[tuple[str, str]],
    published_at: str | None = None,
) -> dict[str, Any]:
    clips = [
        {"name": safe_clip_name(name), "camera": camera, "mode": mode}
        for name, camera in clip_names
    ]
    return {
        "schema": 1,
        "publication_id": publication_id,
        "pass_id": pass_id,
        "mode": mode,
        "video_id": video_id,
        "published_at": published_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "clips": clips,
    }