"""YouTube description and chapter label format."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.constants import REGISTRY_GITHUB_URL  # noqa: E402
from autopilot.planner import _chapters_for_normal  # noqa: E402
from autopilot.timeline import Slot, Trip  # noqa: E402
from autopilot.youtube import build_description, normalize_youtube_description  # noqa: E402


def test_chapter_label_has_span_and_duration_without_colons():
    start = datetime(2026, 12, 4, 20, 2, 22)
    end = datetime(2026, 12, 4, 20, 20, 3)
    slot = Slot(index=0, trip_index=1, start=start, duration_s=1061.32, front=None, back=None)
    trip = Trip(index=1, mode="Normal", start=start, end=end, slots=[slot])
    chapters = _chapters_for_normal([trip], [slot])
    assert len(chapters) == 1
    label = chapters[0].label
    assert label.startswith("Trip 1 (Начало 2026-12-04 20.02.22")
    assert "Конец: 2026-12-04 20.20.03" in label
    assert "длительность 17 мин 41 с" in label
    assert "20:02" not in label
    assert "20:20" not in label


def test_description_links_registry_map():
    text = build_description(
        pass_id="bench3",
        mode="Normal",
        publication_index=1,
        chapters=[{"offset_s": 0, "label": "Trip 1 (Начало 2026-12-04 20.02.22)"}],
    )
    assert f"Карта публикаций: {REGISTRY_GITHUB_URL}" in text
    assert "00:00 Trip 1" in text


def test_normalize_description_dots_wall_times_keeps_chapter_ts():
    raw = (
        "Тип: простые записи\n\n"
        "0:00  09.11.2026 09:39:00 — 09.11.2026 09:47:56\n"
        "9:23  09.11.2026 09:48:23 — 09.11.2026 10:59:23\n"
    )
    text = normalize_youtube_description(raw)
    assert f"Карта публикаций: {REGISTRY_GITHUB_URL}" in text
    assert "0:00  09.11.2026 09.39.00 — 09.11.2026 09.47.56" in text
    assert "9:23  09.11.2026 09.48.23 — 09.11.2026 10.59.23" in text
    assert "09:39:00" not in text
