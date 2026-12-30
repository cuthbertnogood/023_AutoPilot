"""Pass manifest: publications, chapters, encode segments."""

from __future__ import annotations

import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from autopilot.constants import (
    BITRATE_FAST,
    BITRATE_QUALITY,
    CHAPTER_MIN_SEC,
    ENCODE_SEGMENT_TARGET_SEC,
    MAX_PUBLICATION_SEC,
    MIN_CHAPTERS,
    MODES,
)
from autopilot.io_util import atomic_write_json
from autopilot.timeline import (
    ParsedClip,
    Slot,
    Trip,
    build_slots,
    list_mode_clips,
    mode_fps,
    pair_clips,
    probe_clips,
    slot_duration,
    split_normal_trips,
    trips_for_mode,
)


@dataclass
class Chapter:
    label: str
    offset_s: float
    trip_index: int


@dataclass
class EncodeSegment:
    id: str
    mode: str
    publication_index: int
    trip_index: int
    slot_start: int
    slot_end: int
    duration_s: float
    frame_count: int
    path: str
    status: str = "pending"


@dataclass
class PublicationPlan:
    index: int
    mode: str
    title: str
    duration_s: float
    estimated_bytes: int
    chapters: list[Chapter]
    segments: list[EncodeSegment]
    output_rel: str
    upload_status: str = "pending"
    video_id: str | None = None


@dataclass
class PassManifest:
    schema: int = 1
    pass_id: str = ""
    created_at: str = ""
    card_root: str = ""
    profile: str = "fast"
    privacy: str = "private"
    bitrate: str = BITRATE_QUALITY
    fps_by_mode: dict[str, int] = field(default_factory=dict)
    publications: list[PublicationPlan] = field(default_factory=list)
    bad_clips: list[str] = field(default_factory=list)
    excluded_trips: list[int] = field(default_factory=list)
    upload_sessions: dict[str, Any] = field(default_factory=dict)
    phase: str = "planned"
    progress: dict[str, Any] = field(default_factory=dict)


def _bitrate_for_profile(profile: str) -> str:
    return BITRATE_FAST if profile == "fast" else BITRATE_QUALITY


def _slot_uses_registry(slot: Slot, published: set[str]) -> bool:
    names: list[str] = []
    if slot.front:
        names.append(slot.front.name)
    if slot.back:
        names.append(slot.back.name)
    if not names:
        return False
    return any(n not in published for n in names)


def _trips_for_filtered_slots(
    slots: list[Slot], mode: str, trips_all: list[Trip]
) -> list[Trip]:
    if mode != "Normal":
        return trips_for_mode(slots, mode)
    by_idx: dict[int, list[Slot]] = {}
    for s in slots:
        by_idx.setdefault(s.trip_index, []).append(s)
    starts = {t.index: t.start for t in trips_all}
    trips: list[Trip] = []
    for idx in sorted(by_idx):
        sl = by_idx[idx]
        start = starts.get(idx, sl[0].start)
        end = sl[-1].start + timedelta(seconds=sl[-1].duration_s)
        trips.append(
            Trip(
                index=idx,
                mode=mode,
                start=start,
                end=end,
                slots=list(sl),
            )
        )
    return trips


def _limit_normal_trips(
    slots: list[Slot], trips: list[Trip], max_trips: int
) -> tuple[list[Slot], list[Trip]]:
    if max_trips <= 0 or not trips:
        return slots, trips
    keep = {t.index for t in sorted(trips, key=lambda t: t.index)[:max_trips]}
    lim_slots = [s for s in slots if s.trip_index in keep]
    lim_trips = [t for t in trips if t.index in keep]
    return lim_slots, lim_trips


def _filter_slots(slots: list[Slot], published: set[str]) -> list[Slot]:
    out: list[Slot] = []
    for s in slots:
        if not _slot_uses_registry(s, published):
            continue
        out.append(s)
    return out


def _merge_short_chapters(chapters: list[Chapter], total_dur: float) -> list[Chapter]:
    if len(chapters) < MIN_CHAPTERS:
        return []
    merged = list(chapters)
    changed = True
    while changed and len(merged) >= MIN_CHAPTERS:
        changed = False
        for i, ch in enumerate(merged):
            next_off = merged[i + 1].offset_s if i + 1 < len(merged) else total_dur
            seg_len = next_off - ch.offset_s
            if seg_len < CHAPTER_MIN_SEC and len(merged) > 1:
                merged.pop(i)
                changed = True
                break
    return merged if len(merged) >= MIN_CHAPTERS else []


def _yt_wall(dt) -> str:
    """Wall clock for chapter titles; dots so YouTube does not link HH:MM."""
    return dt.strftime("%Y-%m-%d %H.%M.%S")


def _yt_duration(seconds: float) -> str:
    """Chapter length without colons, so YouTube does not turn it into a link."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m:02d} мин {s:02d} с"
    return f"{m} мин {s:02d} с"


def _chapters_for_normal(trips: list[Trip], pub_slots: list[Slot]) -> list[Chapter]:
    trip_idxs = {s.trip_index for s in pub_slots}
    offset = 0.0
    chapters: list[Chapter] = []
    for trip in trips:
        if trip.index not in trip_idxs:
            continue
        dur = trip.duration_s
        chapters.append(
            Chapter(
                label=(
                    f"Trip {trip.index} "
                    f"(Начало {_yt_wall(trip.start)} — "
                    f"Конец: {_yt_wall(trip.end)} "
                    f"длительность {_yt_duration(dur)})"
                ),
                offset_s=offset,
                trip_index=trip.index,
            )
        )
        offset += dur
    return chapters


def _split_publications(
    mode: str,
    slots: list[Slot],
    trips: list[Trip],
    *,
    profile: str,
    pass_id: str,
) -> list[PublicationPlan]:
    if not slots:
        return []
    fps = mode_fps(mode)
    bitrate = _bitrate_for_profile(profile)
    bytes_per_sec = 2_000_000 if profile == "fast" else 4_000_000
    pubs: list[PublicationPlan] = []
    cur_slots: list[Slot] = []
    cur_trips: list[Trip] = []
    cur_dur = 0.0
    pub_index = 1

    def flush() -> None:
        nonlocal pub_index, cur_slots, cur_trips, cur_dur
        if not cur_slots:
            return
        dur = sum(s.duration_s for s in cur_slots)
        chapters: list[Chapter] = []
        if mode == "Normal":
            chapters = _chapters_for_normal(trips, cur_slots)
            chapters = _merge_short_chapters(chapters, dur)
        segs = _encode_segments_for_slots(
            cur_slots,
            mode=mode,
            publication_index=pub_index,
            fps=fps,
            pass_id=pass_id,
        )
        date_from = cur_slots[0].start.strftime("%Y-%m-%d")
        date_to = cur_slots[-1].start.strftime("%Y-%m-%d")
        title = f"70mai {mode} {date_from}" + (f" – {date_to}" if date_to != date_from else "")
        pubs.append(
            PublicationPlan(
                index=pub_index,
                mode=mode,
                title=title,
                duration_s=dur,
                estimated_bytes=int(dur * bytes_per_sec),
                chapters=chapters,
                segments=segs,
                output_rel=f"{mode.lower()}_pass_{pub_index:02d}.mp4",
            )
        )
        pub_index += 1
        cur_slots = []
        cur_trips = []
        cur_dur = 0.0

    trip_by_idx = {t.index: t for t in trips}
    slot_trip_order = sorted({s.trip_index for s in slots})
    for trip_idx in slot_trip_order:
        trip = trip_by_idx.get(trip_idx)
        if not trip:
            continue
        trip_slots = [s for s in slots if s.trip_index == trip_idx]
        if cur_dur + trip.duration_s > MAX_PUBLICATION_SEC and cur_slots:
            flush()
        if trip.duration_s > MAX_PUBLICATION_SEC:
            if cur_slots:
                flush()
            offset_slots: list[Slot] = []
            acc = 0.0
            for s in trip_slots:
                if acc + s.duration_s > MAX_PUBLICATION_SEC and offset_slots:
                    cur_slots = offset_slots
                    cur_dur = sum(x.duration_s for x in cur_slots)
                    flush()
                    offset_slots = []
                    acc = 0.0
                offset_slots.append(s)
                acc += s.duration_s
            if offset_slots:
                cur_slots = offset_slots
                cur_dur = acc
                flush()
            continue
        cur_slots.extend(trip_slots)
        cur_trips.append(trip)
        cur_dur += trip.duration_s
    flush()
    return pubs


def _encode_segments_for_slots(
    slots: list[Slot],
    *,
    mode: str,
    publication_index: int,
    fps: int,
    pass_id: str,
) -> list[EncodeSegment]:
    segments: list[EncodeSegment] = []
    seg_i = 0
    batch: list[Slot] = []
    batch_dur = 0.0
    trip_idx = None

    def flush_batch() -> None:
        nonlocal seg_i, batch, batch_dur
        if not batch:
            return
        dur = sum(s.duration_s for s in batch)
        frames = int(round(dur * fps))
        seg_i += 1
        seg_id = f"{mode.lower()}_{publication_index:02d}_seg_{seg_i:03d}"
        segments.append(
            EncodeSegment(
                id=seg_id,
                mode=mode,
                publication_index=publication_index,
                trip_index=int(trip_idx or batch[0].trip_index),
                slot_start=batch[0].index,
                slot_end=batch[-1].index,
                duration_s=dur,
                frame_count=frames,
                path=f"segments/{seg_id}.mp4",
            )
        )
        batch = []
        batch_dur = 0.0

    for slot in slots:
        if trip_idx is None:
            trip_idx = slot.trip_index
        if slot.trip_index != trip_idx and batch:
            flush_batch()
            trip_idx = slot.trip_index
        if batch_dur + slot.duration_s > ENCODE_SEGMENT_TARGET_SEC and batch:
            flush_batch()
            trip_idx = slot.trip_index
        batch.append(slot)
        batch_dur += slot.duration_s
    flush_batch()
    return segments


def plan_pass(
    card_root: Path,
    published: set[str],
    *,
    pass_id: str | None = None,
    profile: str = "fast",
    privacy: str = "private",
    probe: bool = True,
    modes: tuple[str, ...] | None = None,
    max_trips: int = 0,
) -> PassManifest:
    pid = pass_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    manifest = PassManifest(
        pass_id=pid,
        created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        card_root=str(card_root),
        profile=profile,
        privacy=privacy,
        bitrate=_bitrate_for_profile(profile),
    )
    mode_list = modes if modes is not None else ("Normal", "Event", "Parking")
    for mode in mode_list:
        if mode not in MODES:
            continue
        manifest.fps_by_mode[mode] = mode_fps(mode)
        clips = list_mode_clips(card_root, mode)
        if probe and clips:
            probe_clips(clips)
        elif clips:
            for c in clips:
                if c.duration_s is None:
                    c.duration_s = 60.0
        pairs = pair_clips(clips)
        slots = build_slots(pairs, mode=mode)
        if mode == "Normal":
            split_normal_trips(slots)
        trips_all = trips_for_mode(slots, mode)
        slots = _filter_slots(slots, published)
        if not slots:
            continue
        trips = _trips_for_filtered_slots(slots, mode, trips_all)
        if mode == "Normal" and max_trips > 0:
            slots, trips = _limit_normal_trips(slots, trips, max_trips)
            if not slots:
                continue
        pubs = _split_publications(mode, slots, trips, profile=profile, pass_id=pid)
        manifest.publications.extend(pubs)
    return manifest


def manifest_pass_dir(passes_root: Path, pass_id: str) -> Path:
    return passes_root / pass_id


def write_manifest(manifest: PassManifest, pass_dir: Path) -> Path:
    pass_dir.mkdir(parents=True, exist_ok=True)
    (pass_dir / "segments").mkdir(exist_ok=True)
    path = pass_dir / "manifest.json"
    atomic_write_json(path, manifest_to_dict(manifest))
    return path


def load_manifest(pass_dir: Path) -> PassManifest:
    from autopilot.io_util import read_json

    raw = read_json(pass_dir / "manifest.json")
    return manifest_from_dict(raw)


def manifest_to_dict(manifest: PassManifest) -> dict[str, Any]:
    def pub_dict(p: PublicationPlan) -> dict[str, Any]:
        return {
            "index": p.index,
            "mode": p.mode,
            "title": p.title,
            "duration_s": p.duration_s,
            "estimated_bytes": p.estimated_bytes,
            "chapters": [asdict(c) for c in p.chapters],
            "segments": [asdict(s) for s in p.segments],
            "output_rel": p.output_rel,
            "upload_status": p.upload_status,
            "video_id": p.video_id,
        }

    return {
        "schema": manifest.schema,
        "pass_id": manifest.pass_id,
        "created_at": manifest.created_at,
        "card_root": manifest.card_root,
        "profile": manifest.profile,
        "privacy": manifest.privacy,
        "bitrate": manifest.bitrate,
        "fps_by_mode": manifest.fps_by_mode,
        "publications": [pub_dict(p) for p in manifest.publications],
        "bad_clips": manifest.bad_clips,
        "excluded_trips": manifest.excluded_trips,
        "upload_sessions": manifest.upload_sessions,
        "phase": manifest.phase,
        "progress": manifest.progress,
    }


def manifest_from_dict(raw: dict[str, Any]) -> PassManifest:
    pubs: list[PublicationPlan] = []
    for p in raw.get("publications") or []:
        chapters = [Chapter(**c) for c in p.get("chapters") or []]
        segments = [EncodeSegment(**s) for s in p.get("segments") or []]
        pubs.append(
            PublicationPlan(
                index=int(p["index"]),
                mode=str(p["mode"]),
                title=str(p["title"]),
                duration_s=float(p["duration_s"]),
                estimated_bytes=int(p.get("estimated_bytes") or 0),
                chapters=chapters,
                segments=segments,
                output_rel=str(p["output_rel"]),
                upload_status=str(p.get("upload_status") or "pending"),
                video_id=p.get("video_id"),
            )
        )
    return PassManifest(
        schema=int(raw.get("schema") or 1),
        pass_id=str(raw.get("pass_id") or ""),
        created_at=str(raw.get("created_at") or ""),
        card_root=str(raw.get("card_root") or ""),
        profile=str(raw.get("profile") or "fast"),
        privacy=str(raw.get("privacy") or "private"),
        bitrate=str(raw.get("bitrate") or BITRATE_QUALITY),
        fps_by_mode=dict(raw.get("fps_by_mode") or {}),
        publications=pubs,
        bad_clips=list(raw.get("bad_clips") or []),
        excluded_trips=list(raw.get("excluded_trips") or []),
        upload_sessions=dict(raw.get("upload_sessions") or {}),
        phase=str(raw.get("phase") or "planned"),
        progress=dict(raw.get("progress") or {}),
    )


def estimate_disk_bytes(manifest: PassManifest) -> int:
    rate = 2_000_000 if manifest.profile == "fast" else 4_000_000
    peak = 512 * 1024 * 1024
    for pub in manifest.publications:
        seg_bytes = sum(int(s.duration_s * rate) for s in pub.segments)
        peak = max(peak, seg_bytes + pub.estimated_bytes)
    return peak


def check_free_space(pass_dir: Path, manifest: PassManifest) -> None:
    need = estimate_disk_bytes(manifest)
    # pass_dir may not exist yet; anchor "/" on macOS would be the system disk.
    probe = pass_dir if pass_dir.is_dir() else pass_dir.parent
    while not probe.is_dir() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if usage.free < need:
        raise OSError(
            f"Need ~{need // (1024**3)} GiB free on media volume, have {usage.free // (1024**3)} GiB"
        )