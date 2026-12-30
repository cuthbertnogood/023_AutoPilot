"""YouTube OAuth and resumable upload (wraps 70mai_project/lib when available)."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable

from autopilot.constants import REGISTRY_GITHUB_URL
from autopilot_paths import autopilot_config_dir

_CONFIG = autopilot_config_dir()
DEFAULT_CREDENTIALS = _CONFIG / "youtube_credentials.json"
DEFAULT_TOKEN = _CONFIG / "youtube_token.json"
LEGACY_CREDENTIALS = Path.home() / ".config" / "70mai" / "youtube_credentials.json"
LEGACY_TOKEN = Path.home() / ".config" / "70mai" / "youtube_token.json"
_LEGACY_LIB = Path(__file__).resolve().parents[2].parent / "70mai_project" / "lib"


class YouTubeError(RuntimeError):
    pass


def ensure_config_dir() -> Path:
    _CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
    return _CONFIG


def seed_oauth_from_legacy() -> dict[str, bool]:
    ensure_config_dir()
    out = {"credentials": False, "token": False}
    if not DEFAULT_CREDENTIALS.is_file() and LEGACY_CREDENTIALS.is_file():
        shutil.copy2(LEGACY_CREDENTIALS, DEFAULT_CREDENTIALS)
        DEFAULT_CREDENTIALS.chmod(0o600)
        out["credentials"] = True
    if not DEFAULT_TOKEN.is_file() and LEGACY_TOKEN.is_file():
        shutil.copy2(LEGACY_TOKEN, DEFAULT_TOKEN)
        DEFAULT_TOKEN.chmod(0o600)
        out["token"] = True
    return out


def _import_uploader():
    if not _LEGACY_LIB.is_dir():
        raise YouTubeError(f"70mai upload lib not found: {_LEGACY_LIB}")
    if str(_LEGACY_LIB) not in sys.path:
        sys.path.insert(0, str(_LEGACY_LIB))
    import youtube_upload  # type: ignore[import-untyped]

    return youtube_upload


def check_ready() -> tuple[bool, str]:
    seed_oauth_from_legacy()
    if not DEFAULT_CREDENTIALS.is_file():
        return False, f"Missing OAuth client JSON: {DEFAULT_CREDENTIALS}"
    if not DEFAULT_TOKEN.is_file():
        return False, f"Missing token: {DEFAULT_TOKEN} (run: autopilot_cli.py auth)"
    try:
        yu = _import_uploader()
        return yu.check_youtube_upload_ready(DEFAULT_CREDENTIALS, DEFAULT_TOKEN)
    except Exception as exc:
        return False, str(exc)


def run_browser_auth() -> None:
    yu = _import_uploader()
    ensure_config_dir()
    yu.load_credentials(DEFAULT_CREDENTIALS, DEFAULT_TOKEN)


def format_chapters(chapters: list[dict[str, Any]]) -> str:
    lines = []
    for ch in chapters:
        sec = int(ch.get("offset_s") or 0)
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        ts = f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
        lines.append(f"{ts} {ch.get('label', 'Chapter')}")
    return "\n".join(lines)


_WALL_TIME_RE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)")
_LINE_HEAD_TS_RE = re.compile(
    r"^(?P<head>(?:https://youtu\.be/\S+\?t=\d+\s+)?)(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)(?P<rest>\s+.*)?$"
)


def _dots_wall_times(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        hh, mm, ss = m.group(1), m.group(2), m.group(3)
        return f"{hh}.{mm}.{ss}" if ss is not None else f"{hh}.{mm}"

    return _WALL_TIME_RE.sub(repl, text)


def normalize_youtube_description(text: str) -> str:
    """Keep leading chapter/seek timestamps; wall-clock times become dotted."""
    out: list[str] = []
    for line in (text or "").splitlines():
        m = _LINE_HEAD_TS_RE.match(line)
        if m and (m.group("rest") or m.group("head")):
            rest = _dots_wall_times(m.group("rest") or "")
            out.append(f"{m.group('head')}{m.group('ts')}{rest}")
        else:
            out.append(_dots_wall_times(line))
    body = "\n".join(out).rstrip()
    link = f"Карта публикаций: {REGISTRY_GITHUB_URL}"
    if link not in body:
        body = f"{link}\n\n{body}" if body else link
    return body + ("\n" if body else "")


def build_description(
    *,
    pass_id: str,
    mode: str,
    publication_index: int,
    chapters: list[dict[str, Any]],
) -> str:
    parts = [
        f"autopilot_pass_id={pass_id}",
        f"autopilot_mode={mode}",
        f"autopilot_publication={publication_index}",
        f"Карта публикаций: {REGISTRY_GITHUB_URL}",
    ]
    if chapters:
        parts.append("")
        parts.append("Chapters:")
        parts.extend(format_chapters(chapters).splitlines())
    return "\n".join(parts)


def upload_publication(
    video_path: Path,
    *,
    title: str,
    description: str,
    privacy: str,
    session_key: str,
    session_store: dict[str, Any],
    on_progress: Callable[[int], None] | None = None,
    resume: bool = True,
) -> str:
    yu = _import_uploader()
    sess_path = ensure_config_dir() / f"upload_{session_key}.json"
    stored = session_store.get(session_key)
    if stored and stored.get("upload_url"):
        sess_path.write_text(json.dumps(stored, indent=2), encoding="utf-8")
    video_id = yu.upload_video(
        video_path,
        title=title,
        description=description,
        privacy=privacy,
        credentials_path=DEFAULT_CREDENTIALS,
        token_path=DEFAULT_TOKEN,
        session_path=sess_path,
        resume=resume,
        on_progress=on_progress,
        diag_log=None,
    )
    if sess_path.is_file():
        session_store[session_key] = json.loads(sess_path.read_text(encoding="utf-8"))
        session_store[session_key]["video_id"] = video_id
        sess_path.unlink(missing_ok=True)
    return video_id


def measure_upload_mbps(sample_mb: float = 4.0) -> float:
    """Rough upload speed via HEAD to Google APIs (not a full upload)."""
    import urllib.request

    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen("https://www.googleapis.com/", timeout=10) as resp:
            resp.read(min(int(sample_mb * 1024 * 1024), 65536))
    except OSError as exc:
        raise YouTubeError(f"Network check failed: {exc}") from exc
    elapsed = max(time.perf_counter() - t0, 0.001)
    return (65536 * 8) / elapsed / 1_000_000