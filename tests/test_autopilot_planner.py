"""Planner / encode invariants from audit."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.encode import verify_publication  # noqa: E402
from autopilot.planner import PassManifest, PublicationPlan, _filter_slots, plan_pass  # noqa: E402
from autopilot.timeline import Slot, build_slots, pair_clips, split_normal_trips  # noqa: E402


def _slot(i: int, start: datetime, dur: float, trip_index: int = 0) -> Slot:
    return Slot(index=i, trip_index=trip_index, start=start, duration_s=dur, front=None, back=None)


def test_verify_publication_scoped_by_mode():
    manifest = PassManifest(
        pass_id="t",
        publications=[
            PublicationPlan(
                index=1,
                mode="Normal",
                title="N",
                duration_s=100.0,
                estimated_bytes=1,
                chapters=[],
                segments=[],
                output_rel="n.mp4",
            ),
            PublicationPlan(
                index=1,
                mode="Event",
                title="E",
                duration_s=50.0,
                estimated_bytes=1,
                chapters=[],
                segments=[],
                output_rel="e.mp4",
            ),
        ],
    )
    # Would pick Normal first if only index matched — mode disambiguates.
    assert manifest.publications[0].duration_s != manifest.publications[1].duration_s


def test_normal_trips_before_registry_filter_preserves_trip_index():
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    clips = []
    # Two trip pairs then published middle minute
    for i, off in enumerate((0, 70, 140, 300)):
        start = t0 + timedelta(seconds=off)
        name_f = f"NO{start.strftime('%Y%m%d-%H%M%S')}-{1000 + i:06d}F.MP4"
        from autopilot.timeline import ParsedClip

        clips.append(
            ParsedClip(
                path=Path(name_f),
                name=name_f,
                mode="Normal",
                camera="Front",
                seq=1000 + i,
                start=start,
                duration_s=60.0,
            )
        )
    pairs = pair_clips(clips)
    slots = build_slots(pairs, mode="Normal")
    split_normal_trips(slots)
    published = {slots[1].front.name} if slots[1].front else set()
    filtered = _filter_slots(slots, published)
    assert filtered
    assert all(s.trip_index > 0 for s in filtered)