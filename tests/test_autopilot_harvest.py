"""Harvest remap, card-ejectable, resume without SD, status snapshot."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.runner import _slots_for_publications  # noqa: E402
from autopilot.harvest import (  # noqa: E402
    DATA_RESERVE_GIB,
    HarvestController,
    HarvestIndex,
    enrich_harvest_eject,
    input_source_for_slots,
    pause_reason,
    records_to_slots,
    remap_slots,
    slots_to_records,
)
from autopilot.planner import EncodeSegment, PublicationPlan, manifest_from_dict  # noqa: E402
from autopilot.status_snapshot import PIPELINE_STAGES, build_snapshot  # noqa: E402
from autopilot.timeline import ParsedClip, Slot  # noqa: E402


def test_slots_for_publications_keeps_planned_indices() -> None:
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    slots = [
        Slot(index=i, trip_index=1 if i < 10 else 4, start=t0, duration_s=60.0, front=None, back=None)
        for i in range(12)
    ]
    pub = PublicationPlan(
        index=1,
        mode="Normal",
        title="t",
        duration_s=120.0,
        estimated_bytes=1,
        chapters=[],
        segments=[
            EncodeSegment(
                id="s",
                mode="Normal",
                publication_index=1,
                trip_index=4,
                slot_start=10,
                slot_end=11,
                duration_s=120.0,
                frame_count=3000,
                path="x.mp4",
            )
        ],
        output_rel="n.mp4",
    )
    kept = _slots_for_publications(slots, [pub], "Normal")
    assert [s.index for s in kept] == [10, 11]
    assert len(kept) <= 1 + pub.segments[0].slot_end - pub.segments[0].slot_start


def test_pause_reason_data_reserve() -> None:
    reserve = int(DATA_RESERVE_GIB * 1024**3)
    assert pause_reason(0, None, reserve - 1, reserve) == "data_reserve"
    assert pause_reason(0, None, reserve, reserve) is None
    cap = 4 * 1024**3
    assert pause_reason(cap, cap, reserve * 2, reserve) == "buffer_cap"


def _clip(tmp: Path, name: str, *, data: bytes = b"abc") -> ParsedClip:
    path = tmp / name
    path.write_bytes(data)
    parsed = ParsedClip(
        path=path,
        name=name,
        mode="Normal",
        camera="Front" if name.endswith("F.MP4") else "Back",
        seq=1,
        start=datetime(2026, 1, 1, 12, 0, 0),
        duration_s=60.0,
    )
    return parsed


def test_remap_prefers_spill(tmp_path: Path) -> None:
    spill = tmp_path / "spill"
    orig = tmp_path / "originals"
    spill.mkdir()
    orig.mkdir()
    name = "NO20260101-120000-000001F.MP4"
    (spill / name).write_bytes(b"spill")
    (orig / name).write_bytes(b"king")
    clip = _clip(tmp_path, name)
    slot = Slot(index=7, trip_index=4, start=clip.start, duration_s=60.0, front=clip, back=None)

    def resolve(n: str) -> Path:
        if (spill / n).is_file():
            return spill / n
        return orig / n

    remapped = remap_slots([slot], resolve)
    assert remapped[0].index == 7
    assert remapped[0].front.path == spill / name
    assert input_source_for_slots(remapped, spill) == "data"


def test_harvest_card_ejectable_before_drain(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTOPILOT_BENCH_CACHE_ROOT", str(tmp_path / "cache"))
    monkeypatch.setenv("AUTOPILOT_SKIP_NOTIFY", "1")
    sd = tmp_path / "sd"
    sd.mkdir()
    name = "NO20260101-120000-000001F.MP4"
    clip = _clip(sd, name, data=os.urandom(64 * 1024))
    pass_dir = tmp_path / "pass"
    pass_dir.mkdir()
    notified: list[int] = []
    ctl = HarvestController("t1", pass_dir, notify=lambda: notified.append(1))
    slot = Slot(index=12, trip_index=4, start=clip.start, duration_s=60.0, front=clip, back=None)
    ctl.remember_slots({"Normal": [slot]})
    ctl.ensure([clip])
    assert ctl.index.copy_complete
    assert ctl.index.card_ejectable
    snap = ctl.snapshot()
    assert snap["eta_s"] == 0.0
    assert snap["time_to_eject_s"] is not None
    assert notified == [1]
    assert ctl.path_for(name, wait=False).is_file()
    loaded = HarvestIndex.from_dict(ctl.index.to_dict())
    slots = records_to_slots(loaded.slots_by_mode["Normal"], ctl.files_by_name(), ctl.path_for)
    assert slots[0].index == 12
    assert slots[0].trip_index == 4
    ctl.wait_drain()
    assert ctl.index.drain_complete
    ctl.cleanup_spill()


def test_resume_slots_without_sd(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTOPILOT_BENCH_CACHE_ROOT", str(tmp_path / "cache"))
    monkeypatch.setenv("AUTOPILOT_SKIP_NOTIFY", "1")
    sd = tmp_path / "sd"
    sd.mkdir()
    name = "NO20260101-120000-000001B.MP4"
    clip = _clip(sd, name, data=b"back-clip")
    pass_dir = tmp_path / "pass"
    pass_dir.mkdir()
    first = HarvestController("t2", pass_dir, notify=lambda: None)
    slot = Slot(index=3, trip_index=4, start=clip.start, duration_s=60.0, front=None, back=clip)
    first.remember_slots({"Normal": [slot]})
    first.ensure([clip])
    first.wait_drain()
    # Pretend SD is gone.
    clip.path.unlink()
    second = HarvestController("t2", pass_dir, notify=lambda: None)
    assert second.index.copy_complete
    second.ensure()
    slots = second.slots_for_mode("Normal")
    assert slots[0].index == 3
    assert slots[0].back is not None
    assert slots[0].back.path.is_file()
    second.wait_drain()


def test_snapshot_harvest_status(tmp_path: Path) -> None:
    raw = {
        "schema": 1,
        "pass_id": "testpass",
        "created_at": "2026-01-01T00:00:00Z",
        "card_root": "/tmp/card",
        "profile": "fast",
        "privacy": "private",
        "bitrate": "8M",
        "fps_by_mode": {"Normal": 25},
        "publications": [],
        "bad_clips": [],
        "excluded_trips": [],
        "upload_sessions": {},
        "phase": "running",
        "progress": {"stage": "harvest", "pct": 40},
        "status": "harvest",
        "card_ejectable": False,
        "harvest": {
            "copy_complete": False,
            "drain_complete": False,
            "card_ejectable": False,
            "files_done": 1,
            "files_total": 4,
        },
    }
    (tmp_path / "manifest.json").write_text(__import__("json").dumps(raw), encoding="utf-8")
    (tmp_path / "status.json").write_text(__import__("json").dumps(raw), encoding="utf-8")
    snap = build_snapshot(tmp_path, manifest_from_dict(raw), {})
    assert snap["status"] == "harvest"
    assert snap["card_ejectable"] is False
    assert snap["harvest"]["eta_s"] is None
    ids = [n["id"] for n in snap["pipeline"]["nodes"]]
    assert ids == list(PIPELINE_STAGES)
    by_id = {n["id"]: n["state"] for n in snap["pipeline"]["nodes"]}
    assert by_id["harvest"] == "active"
    assert by_id["encode"] == "wait"

    raw["card_ejectable"] = True
    raw["harvest"]["card_ejectable"] = True
    raw["progress"] = {"stage": "encode", "pct": 10}
    raw["status"] = "encode"
    (tmp_path / "status.json").write_text(__import__("json").dumps(raw), encoding="utf-8")
    snap2 = build_snapshot(tmp_path, manifest_from_dict(raw), {})
    assert snap2["card_ejectable"] is True
    assert snap2["harvest"]["eta_s"] == 0.0
    by_id2 = {n["id"]: n["state"] for n in snap2["pipeline"]["nodes"]}
    assert by_id2["harvest"] == "done"
    assert by_id2["drain"] == "active"
    assert by_id2["encode"] == "active"


def test_enrich_harvest_eject_eta_from_bytes_and_speed() -> None:
    mid = enrich_harvest_eject(
        {
            "copy_complete": False,
            "card_ejectable": False,
            "bytes_done": 50 * 1024 * 1024,
            "bytes_total": 150 * 1024 * 1024,
            "mb_s": 50.0,
            "elapsed_s": 1.0,
        }
    )
    assert mid["eta_s"] == 2.0
    done = enrich_harvest_eject(
        {"copy_complete": True, "card_ejectable": True, "time_to_eject_s": 193.956}
    )
    assert done["eta_s"] == 0.0
    assert done["elapsed_s"] == 194.0
