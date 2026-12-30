"""Registry git operations."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.registry import (  # noqa: E402
    build_publication_doc,
    commit_publication,
    init_registry,
    is_initialized,
    load_published_clip_names,
)


def _bare_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    return path


def test_registry_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        repo = _bare_repo(Path(tmp) / "reg")
        init_registry(repo)
        assert is_initialized(repo)
        doc = build_publication_doc(
            publication_id="t1",
            pass_id="p1",
            mode="Normal",
            video_id="abc",
            clip_names=[("NO20260101-120000-000001F.MP4", "Front")],
        )
        commit_publication(repo, doc)
        names = load_published_clip_names(repo)
        assert "NO20260101-120000-000001F.MP4" in names
        readme = (repo / "README.md").read_text(encoding="utf-8")
        assert "https://youtu.be/abc" in readme
        assert "`t1`" in readme