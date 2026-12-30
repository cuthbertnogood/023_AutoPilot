"""Synthetic end-to-end pass (private upload)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from autopilot.planner import plan_pass, write_manifest
from autopilot.registry import init_registry, load_published_clip_names, pull_ff_only
from autopilot.runner import pass_dir_for, run_pass
import autopilot_paths as autopilot_paths_mod
from autopilot_paths import autopilot_registry_clone, configured_passes_dir


def run_selftest(*, skip_upload: bool = False) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="autopilot-selftest-"))
    repo = tmp / "registry"
    card = tmp / "card"
    passes = tmp / "passes"
    old_reg = os.environ.get("AUTOPILOT_REGISTRY_CLONE")
    os.environ["AUTOPILOT_REGISTRY_CLONE"] = str(repo)
    try:
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        init_registry(repo)
        (card / "Normal" / "Front").mkdir(parents=True)
        (card / "Normal" / "Back").mkdir(parents=True)
        clip_f = card / "Normal" / "Front" / "NO20260101-120000-000001F.MP4"
        clip_b = card / "Normal" / "Back" / "NO20260101-120000-000001B.MP4"
        for clip in (clip_f, clip_b):
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=640x360:rate=25:duration=8",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=f=440:duration=8",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(clip),
                ],
                check=True,
            )
        manifest = plan_pass(card, set(), pass_id="selftest", profile="fast", probe=True)
        if not manifest.publications:
            raise RuntimeError("no publications in selftest plan")
        pass_dir = passes / manifest.pass_id
        write_manifest(manifest, pass_dir)
        if skip_upload:
            return
        autopilot_paths_mod.configured_passes_dir = lambda: passes  # type: ignore[method-assign]
        os.environ["AUTOPILOT_REGISTRY_CLONE"] = str(repo)
        run_pass(manifest.pass_id, resume=False)
        pull_ff_only(repo)
        if not load_published_clip_names(repo):
            raise RuntimeError("registry empty after selftest")
    finally:
        if old_reg is None:
            os.environ.pop("AUTOPILOT_REGISTRY_CLONE", None)
        else:
            os.environ["AUTOPILOT_REGISTRY_CLONE"] = old_reg
        shutil.rmtree(tmp, ignore_errors=True)