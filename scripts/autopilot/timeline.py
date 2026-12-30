"""Clip inventory, pairing, trips, aligned slots."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from autopilot.constants import (
    CLIP_RE,
    FPS_NORMAL_EVENT,
    FPS_PARKING,
    MODES,
    NORMAL_TRIP_GAP_SEC,
    PAIR_START_MAX_DELTA_SEC,
    PREFIX_TO_MODE,
)
from autopilot.io_util import ffprobe_duration, safe_clip_name


@dataclass
class ParsedClip:
    path: Path
    name: str
    mode: str
    camera: str
    seq: int
    start: datetime
    duration_s: float | None = None

    @property
    def end(self) -> datetime | None:
        if self.duration_s is None:
            return None
        return self.start + timedelta(seconds=self.duration_s)


@dataclass
class Slot:
    index: int
    trip_index: int
    start: datetime
    duration_s: float
    front: ParsedClip | None
    back: ParsedClip | None


@dataclass
class Trip:
    index: int
    mode: str
    start: datetime
    end: datetime
    slots: list[Slot] = field(default_factory=list)

    @property
    def duration_s(self) -> float:
        return sum(s.duration_s for s in self.slots)


def parse_clip_path(path: Path) -> ParsedClip | None:
    m = CLIP_RE.match(path.name)
    if not m:
        return None
    mode = PREFIX_TO_MODE.get(m.group("prefix").upper())
    if mode is None or mode not in MODES:
        return None
    cam = "Front" if m.group("cam").upper() == "F" else "Back"
    dt = datetime.strptime(m.group("date") + m.group("time"), "%Y%m%d%H%M%S")
    return ParsedClip(
        path=path,
        name=safe_clip_name(path.name),
        mode=mode,
        camera=cam,
        seq=int(m.group("seq")),
        start=dt,
    )


def list_mode_clips(card_root: Path, mode: str) -> list[ParsedClip]:
    out: list[ParsedClip] = []
    for camera in ("Front", "Back"):
        folder = card_root / mode / camera
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if not entry.is_file():
                continue
            clip = parse_clip_path(entry)
            if clip:
                out.append(clip)
    return out


def probe_clips(clips: Iterable[ParsedClip], *, workers: int = 8) -> None:
    items = [c for c in clips if c.duration_s is None]

    def one(c: ParsedClip) -> tuple[str, float]:
        return c.name, ffprobe_duration(c.path)

    if not items:
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, c): c for c in items}
        for fut in as_completed(futures):
            clip = futures[fut]
            clip.duration_s = fut.result()[1]


def pair_clips(clips: list[ParsedClip]) -> list[tuple[ParsedClip | None, ParsedClip | None]]:
    by_seq: dict[int, dict[str, ParsedClip]] = {}
    for c in clips:
        by_seq.setdefault(c.seq, {})[c.camera] = c
    pairs: list[tuple[ParsedClip | None, ParsedClip | None]] = []
    for seq in sorted(by_seq):
        row = by_seq[seq]
        f = row.get("Front")
        b = row.get("Back")
        if f and b and abs((f.start - b.start).total_seconds()) > PAIR_START_MAX_DELTA_SEC:
            pairs.append((f, None))
            pairs.append((None, b))
        else:
            pairs.append((f, b))
    pairs.sort(
        key=lambda p: (p[0] or p[1]).start  # type: ignore[union-attr]
    )
    return pairs


def slot_duration(front: ParsedClip | None, back: ParsedClip | None) -> float:
    fd = front.duration_s if front else 0.0
    bd = back.duration_s if back else 0.0
    return max(fd or 0.0, bd or 0.0)


def build_slots(
    pairs: list[tuple[ParsedClip | None, ParsedClip | None]],
    *,
    mode: str,
    trip_index_for_all: int | None = None,
) -> list[Slot]:
    slots: list[Slot] = []
    for i, (f, b) in enumerate(pairs):
        anchor = f or b
        if anchor is None:
            continue
        dur = slot_duration(f, b)
        slots.append(
            Slot(
                index=i,
                trip_index=trip_index_for_all if trip_index_for_all is not None else 0,
                start=anchor.start,
                duration_s=dur,
                front=f,
                back=b,
            )
        )
    return slots


def split_normal_trips(slots: list[Slot]) -> list[Trip]:
    if not slots:
        return []
    trips: list[Trip] = []
    cur: list[Slot] = []
    trip_idx = 1
    prev_end: datetime | None = None
    for slot in slots:
        if prev_end is not None:
            gap = (slot.start - prev_end).total_seconds()
            if gap > NORMAL_TRIP_GAP_SEC:
                if cur:
                    trips.append(_trip_from_slots(trip_idx, "Normal", cur))
                    trip_idx += 1
                    cur = []
        cur.append(slot)
        prev_end = slot.start + timedelta(seconds=slot.duration_s)
    if cur:
        trips.append(_trip_from_slots(trip_idx, "Normal", cur))
    for t in trips:
        for s in t.slots:
            s.trip_index = t.index
    return trips


def _trip_from_slots(index: int, mode: str, slots: list[Slot]) -> Trip:
    start = slots[0].start
    end = slots[-1].start + timedelta(seconds=slots[-1].duration_s)
    return Trip(index=index, mode=mode, start=start, end=end, slots=list(slots))


def trips_for_mode(slots: list[Slot], mode: str) -> list[Trip]:
    if mode == "Normal":
        return split_normal_trips(slots)
    if not slots:
        return []
    trip = _trip_from_slots(1, mode, slots)
    for s in trip.slots:
        s.trip_index = 1
    return [trip]


def mode_fps(mode: str) -> int:
    return FPS_PARKING if mode == "Parking" else FPS_NORMAL_EVENT


def count_normal_trips_on_card(card_root: Path, *, probe: bool = False) -> int:
    clips = list_mode_clips(card_root, "Normal")
    if probe:
        probe_clips(clips)
    else:
        for c in clips:
            if c.duration_s is None:
                c.duration_s = 60.0
    pairs = pair_clips(clips)
    slots = build_slots(pairs, mode="Normal")
    return len(split_normal_trips(slots))