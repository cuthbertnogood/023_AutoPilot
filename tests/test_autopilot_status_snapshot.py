"""Tests for web status snapshot."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.planner import manifest_from_dict, manifest_to_dict
from autopilot.status_snapshot import (
    build_snapshot,
    load_pass_manifest,
    parse_ffmpeg_progress_field,
    parse_ffmpeg_progress_out_time_ms,
)


def _minimal_manifest_dict(*, phase: str = "running") -> dict:
    return {
        "schema": 1,
        "pass_id": "testpass",
        "created_at": "2026-01-01T00:00:00Z",
        "card_root": "/tmp/card",
        "profile": "fast",
        "privacy": "private",
        "bitrate": "8M",
        "fps_by_mode": {"Normal": 25},
        "publications": [
            {
                "index": 1,
                "mode": "Normal",
                "title": "test",
                "duration_s": 600.0,
                "estimated_bytes": 1_000_000_000,
                "chapters": [],
                "segments": [
                    {
                        "id": "normal_01_seg_001",
                        "mode": "Normal",
                        "publication_index": 1,
                        "trip_index": 1,
                        "slot_start": 0,
                        "slot_end": 0,
                        "duration_s": 600.0,
                        "frame_count": 15000,
                        "path": "segments/normal_01_seg_001.mp4",
                        "status": "done",
                    },
                    {
                        "id": "normal_01_seg_002",
                        "mode": "Normal",
                        "publication_index": 1,
                        "trip_index": 1,
                        "slot_start": 1,
                        "slot_end": 1,
                        "duration_s": 600.0,
                        "frame_count": 15000,
                        "path": "segments/normal_01_seg_002.mp4",
                        "status": "pending",
                    },
                ],
                "output_rel": "normal_01.mp4",
                "upload_status": "pending",
                "video_id": None,
            }
        ],
        "bad_clips": [],
        "excluded_trips": [],
        "upload_sessions": {"k": {"upload_url": "https://secret.example/upload"}},
        "phase": phase,
        "progress": {},
    }


def test_load_pass_manifest_prefers_fresh_manifest(tmp_path: Path) -> None:
    raw = _minimal_manifest_dict()
    raw["publications"][0]["segments"][0]["status"] = "done"
    man = tmp_path / "manifest.json"
    stat = tmp_path / "status.json"
    stale = json.loads(json.dumps(raw))
    stale["publications"][0]["segments"][0]["status"] = "pending"
    man.write_text(json.dumps(raw), encoding="utf-8")
    stat.write_text(json.dumps(stale), encoding="utf-8")
    newer = time.time() + 2
    os.utime(man, (newer, newer))
    view = load_pass_manifest(tmp_path)
    assert view is not None
    assert view.publications[0].segments[0].status == "done"


def test_infer_encoding_from_part_file(tmp_path: Path) -> None:
    seg = tmp_path / "segments"
    seg.mkdir()
    part = seg / "normal_01_seg_002.part.mp4"
    part.write_bytes(b"x" * 1000)
    manifest = manifest_from_dict(_minimal_manifest_dict())
    snap = build_snapshot(tmp_path, manifest, {}, now=time.time())
    assert snap["progress"]["stage"] == "encode"
    assert snap["progress"]["segment_id"] == "normal_01_seg_002"
    assert snap["publications"][0]["segments"][1]["status"] == "encoding"
    assert snap["publications"][0]["segments"][1]["trip_index"] == 1


def test_timing_stats_per_hour_from_log(tmp_path: Path) -> None:
    raw = _minimal_manifest_dict(phase="running")
    raw["publications"][0]["duration_s"] = 3600.0
    raw["publications"][0]["output_rel"] = "normal_pass_01.mp4"
    man = tmp_path / "manifest.json"
    man.write_text(json.dumps(raw), encoding="utf-8")
    (tmp_path / "worker.log").write_text(
        "pass test running pid=1\n"
        "encode done normal_01_seg_001 in 600s\n"
        "2026-01-01 12:40:00 Uploading: normal_pass_01.mp4 (1.00 GB)\n",
        encoding="utf-8",
    )
    out = tmp_path / "normal_pass_01.mp4"
    out.write_bytes(b"x" * 100)
    manifest = manifest_from_dict(raw)
    snap = build_snapshot(
        tmp_path,
        manifest,
        {},
        now=datetime(2026, 1, 1, 12, 50, 0).timestamp(),
    )
    stats = snap["stats"]
    assert stats["ssd"]["ready"] is True
    assert stats["ssd"]["encode_logged_s"] == 600
    assert stats["youtube"]["wall_s"] == 600.0
    assert stats["youtube"]["per_hour_s"] is not None


def test_snapshot_omits_upload_sessions(tmp_path: Path) -> None:
    manifest = manifest_from_dict(_minimal_manifest_dict())
    snap = build_snapshot(tmp_path, manifest, {"media_root": "/tmp"})
    blob = json.dumps(snap, ensure_ascii=False)
    assert "upload_url" not in blob
    assert "upload_sessions" not in blob


def test_parse_ffmpeg_progress_line() -> None:
    assert parse_ffmpeg_progress_out_time_ms("out_time_ms=12345000") == 12345000
    assert parse_ffmpeg_progress_out_time_ms("out_time_ms=N/A") is None
    assert parse_ffmpeg_progress_out_time_ms("progress=continue") is None
    assert parse_ffmpeg_progress_field("speed=1.23x") == ("speed", "1.23x")
    assert parse_ffmpeg_progress_field("fps=24.50") == ("fps", "24.50")
    assert parse_ffmpeg_progress_field("progress=continue") is None


def test_manifest_to_dict_roundtrip_segments() -> None:
    manifest = manifest_from_dict(_minimal_manifest_dict())
    again = manifest_from_dict(manifest_to_dict(manifest))
    assert len(again.publications[0].segments) == 2