"""paths.json + env overrides for bench media."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

import autopilot_paths as ap


def test_paths_json_defaults(tmp_path: Path, monkeypatch):
    cfg = {
        "sd_card_mount": "/Volumes/TEST_SD",
        "media": {
            "volume_mount": "/Volumes/test-ssd",
            "root_subdir": "MediaRoot",
            "bench_work_subdir": "bench/work",
        },
    }
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(ap, "_PATHS_FILE", paths_file)
    monkeypatch.setattr(ap, "_PATHS_LOCAL", tmp_path / "missing.local.json")
    monkeypatch.setattr(ap, "_CACHE", None)

    assert ap.sd_card_mount() == "/Volumes/TEST_SD"
    assert ap.media_volume_mount() == Path("/Volumes/test-ssd")
    assert ap.configured_media_root() == Path("/Volumes/test-ssd/MediaRoot")
    assert ap.configured_bench_work_dir() == Path("/Volumes/test-ssd/MediaRoot/bench/work")


def test_env_overrides_json(monkeypatch):
    monkeypatch.setenv("AUTOPILOT_SD_MOUNT", "/Volumes/ENV_SD")
    monkeypatch.setenv("AUTOPILOT_MEDIA_VOLUME", "/Volumes/env-vol")
    monkeypatch.setenv("AUTOPILOT_MEDIA_SUBDIR", "AP")
    monkeypatch.setattr(ap, "_CACHE", None)
    assert ap.sd_card_mount() == "/Volumes/ENV_SD"
    assert ap.configured_media_root() == Path("/Volumes/env-vol/AP")