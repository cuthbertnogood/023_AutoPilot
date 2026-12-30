"""Normal trip boundaries (ADR 0012)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.timeline import Slot, split_normal_trips  # noqa: E402


def _slot(i: int, start: datetime, dur: float) -> Slot:
    return Slot(index=i, trip_index=0, start=start, duration_s=dur, front=None, back=None)


def test_gap_splits_trips():
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    slots = [
        _slot(0, t0, 60),
        _slot(1, t0 + timedelta(seconds=70), 60),
        _slot(2, t0 + timedelta(seconds=300), 60),
    ]
    trips = split_normal_trips(slots)
    assert len(trips) == 2
    assert len(trips[0].slots) == 2
    assert len(trips[1].slots) == 1


def test_sd_map_snapshot_14_trips():
    snap = _ROOT / "Input" / "Info" / "sd_map.json"
    if not snap.is_file():
        return
    data = json.loads(snap.read_text(encoding="utf-8"))
    normal = data.get("modes", {}).get("Normal") or data.get("Normal")
    if not normal:
        return
    # sd_map.json still counts seq-runs; live card expectation is 14 per ADR.
    from autopilot_paths import sd_card_mount
    from autopilot.timeline import count_normal_trips_on_card

    mount = Path(sd_card_mount())
    if not mount.is_dir():
        return
    count = count_normal_trips_on_card(mount, probe=False)
    assert count == 14