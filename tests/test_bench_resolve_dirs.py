"""resolve_bench_dirs: SD stage cache vs merge out on media volume."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

import autopilot_paths as ap
from bench_work import enrich_launch_config, resolve_bench_dirs


def test_enrich_launch_fills_dirs_from_work_dir(tmp_path: Path, monkeypatch) -> None:
    media_root = tmp_path / "AutoPilot"
    (media_root / "bench" / "work").mkdir(parents=True)
    cfg = {
        "bench": {
            "split_stage_out": True,
            "cache_root": str(tmp_path / "cache"),
            "stage_subdir": "bench/work/staged",
        },
        "media": {
            "volume_mount": "/Volumes/x",
            "root_subdir": "AutoPilot",
            "bench_work_subdir": "bench/work",
        },
    }
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(ap, "_PATHS_FILE", paths_file)
    monkeypatch.setattr(ap, "_PATHS_LOCAL", tmp_path / "n.local.json")
    monkeypatch.setattr(ap, "_CACHE", None)

    launch = enrich_launch_config({"work_dir": str(media_root / "bench" / "work")})
    assert Path(launch["stage_dir"]) == (
        tmp_path / "cache" / "bench" / "work" / "staged"
    ).resolve()


def test_resolve_explicit_stage_and_out(tmp_path: Path) -> None:
    sd = tmp_path / "staged"
    od = tmp_path / "out"
    dirs = resolve_bench_dirs(stage_dir=sd, merge_dir=od, publish_dir=od)
    assert dirs.stage_dir == sd.resolve()
    assert dirs.merge_dir == od.resolve()
    assert dirs.publish_dir == od.resolve()


def test_explicit_work_dir_splits_stage(tmp_path: Path, monkeypatch) -> None:
    media_root = tmp_path / "AutoPilot"
    (media_root / "bench" / "work").mkdir(parents=True)
    cfg = {
        "bench": {
            "split_stage_out": True,
            "cache_root": str(tmp_path / "cache"),
            "stage_subdir": "bench/work/staged",
        },
    }
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(ap, "_PATHS_FILE", paths_file)
    monkeypatch.setattr(ap, "_PATHS_LOCAL", tmp_path / "missing.local.json")
    monkeypatch.setattr(ap, "_CACHE", None)

    work = media_root / "bench" / "work"
    dirs = resolve_bench_dirs(work_dir=work)
    assert dirs.stage_dir == (tmp_path / "cache" / "bench" / "work" / "staged").resolve()
    assert dirs.merge_dir == (tmp_path / "cache" / "bench" / "work" / "out").resolve()
    assert dirs.publish_dir == (work / "out").resolve()


def test_work_dir_unified_when_split_disabled(tmp_path: Path, monkeypatch) -> None:
    work = tmp_path / "bench" / "work"
    work.mkdir(parents=True)
    cfg = {"bench": {"split_stage_out": False}}
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(ap, "_PATHS_FILE", paths_file)
    monkeypatch.setattr(ap, "_PATHS_LOCAL", tmp_path / "missing.local.json")
    monkeypatch.setattr(ap, "_CACHE", None)

    dirs = resolve_bench_dirs(work_dir=work)
    assert dirs.stage_dir == (work / "staged").resolve()
    assert dirs.merge_dir == (work / "out").resolve()
    assert dirs.publish_dir == (work / "out").resolve()


def test_split_paths_from_config(tmp_path: Path, monkeypatch) -> None:
    media_root = tmp_path / "AutoPilot"
    media_root.mkdir()
    cfg = {
        "bench": {
            "split_stage_out": True,
            "cache_root": str(tmp_path / "cache"),
            "stage_subdir": "bench/work/staged",
        },
        "media": {
            "volume_mount": "/Volumes/test-vol",
            "root_subdir": "AutoPilot",
            "bench_work_subdir": "bench/work",
        },
    }
    paths_file = tmp_path / "paths.json"
    paths_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(ap, "_PATHS_FILE", paths_file)
    monkeypatch.setattr(ap, "_PATHS_LOCAL", tmp_path / "missing.local.json")
    monkeypatch.setattr(ap, "_CACHE", None)
    monkeypatch.setenv("AUTOPILOT_MEDIA_ROOT", str(media_root))

    dirs = resolve_bench_dirs()
    assert dirs.stage_dir == (tmp_path / "cache" / "bench" / "work" / "staged").resolve()
    assert dirs.merge_dir == (tmp_path / "cache" / "bench" / "work" / "out").resolve()
    assert dirs.publish_dir == (media_root / "bench" / "work" / "out").resolve()