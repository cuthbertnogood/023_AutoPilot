"""One-time import from SD /.70mai/ into clip registry."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from autopilot.constants import CLIP_RE
from autopilot.io_util import read_json, safe_clip_name
from autopilot.registry import (
    RegistryError,
    build_publication_doc,
    commit_publication,
    is_initialized,
    load_published_clip_names,
    pull_ff_only,
)

MERGE_KEY_RE = re.compile(
    r"^(?P<mode>Normal|Event|Parking)/(?P<side>Front|Back)/"
    r"(?P<prefix>NO|EV|PA)_(\d{8}-\d{6})_(\d{6})_(?P<cam>[FB])\.mp4$",
    re.IGNORECASE,
)


@dataclass
class LegacyImportPreview:
    publications: list[dict[str, Any]]
    disputed: list[str]
    clip_count: int


def _parse_stamp(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y%m%d-%H%M%S")


def _clip_start(name: str) -> datetime | None:
    m = CLIP_RE.match(name)
    if not m:
        return None
    return datetime.strptime(m.group("date") + m.group("time"), "%Y%m%d%H%M%S")


def _clip_seq(name: str) -> int | None:
    m = CLIP_RE.match(name)
    return int(m.group("seq")) if m else None


def _clips_by_seq_span(
    card_root: Path,
    mode: str,
    camera: str,
    first_name: str,
    last_name: str,
    durations: dict[str, float],
) -> tuple[list[str], float]:
    lo = _clip_seq(first_name)
    hi = _clip_seq(last_name)
    if lo is None or hi is None:
        return [], 0.0
    if lo > hi:
        lo, hi = hi, lo
    prefix = {"Normal": "NO", "Event": "EV", "Parking": "PA"}[mode]
    cam_letter = "F" if camera == "Front" else "B"
    folder = card_root / mode / camera
    found: list[str] = []
    if folder.is_dir():
        for entry in folder.iterdir():
            name = entry.name
            if not name.startswith(prefix) or not name.endswith(f"{cam_letter}.MP4"):
                continue
            seq = _clip_seq(name)
            if seq is not None and lo <= seq <= hi:
                found.append(name)
    if not found:
        for name in durations:
            if not name.startswith(prefix) or not name.endswith(f"{cam_letter}.MP4"):
                continue
            seq = _clip_seq(name)
            if seq is not None and lo <= seq <= hi:
                found.append(name)
    found = sorted(set(found))
    return found, sum(durations.get(n, 60.0) for n in found)


def _clips_in_interval(
    card_root: Path,
    mode: str,
    start: datetime,
    end: datetime,
    camera: str,
    durations: dict[str, float],
    *,
    allow_probe_only: bool = False,
) -> tuple[list[str], float]:
    prefix = {"Normal": "NO", "Event": "EV", "Parking": "PA"}[mode]
    cam_letter = "F" if camera == "Front" else "B"
    folder = card_root / mode / camera
    found: list[str] = []
    if folder.is_dir():
        for entry in sorted(folder.iterdir()):
            name = entry.name
            if not name.endswith(".MP4") or not name.startswith(prefix):
                continue
            ts = _clip_start(name)
            if ts is None:
                continue
            if start <= ts <= end:
                found.append(name)
    if not found and allow_probe_only:
        for name, dur in durations.items():
            if not name.startswith(prefix) or not name.endswith(f"{cam_letter}.MP4"):
                continue
            ts = _clip_start(name)
            if ts is None:
                continue
            if start <= ts <= end:
                found.append(name)
    found = sorted(set(found))
    total_dur = sum(durations.get(n, 60.0) for n in found)
    return found, total_dur


def load_probe_cache(path: Path) -> dict[str, float]:
    if not path.is_file():
        return {}
    raw = read_json(path)
    out: dict[str, float] = {}
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        dur = val.get("duration")
        if dur is None:
            continue
        out[Path(key).name] = float(dur)
    return out


def _parking_from_inventory(seventy: Path) -> list[dict[str, Any]]:
    inv_path = seventy / "import" / "card_inventory.json"
    if not inv_path.is_file():
        return []
    inv = read_json(inv_path)
    pubs_by_vid: dict[str, dict[str, Any]] = {}
    for mode_key, block in (inv.get("record_types") or {}).items():
        if mode_key != "Parking":
            continue
        cy = block.get("clip_youtube") or {}
        for camera in ("Front", "Back"):
            cmap = cy.get(camera) or {}
            for clip_name, meta in cmap.items():
                if not isinstance(meta, dict):
                    continue
                vid = meta.get("video_id")
                if not vid:
                    continue
                doc = pubs_by_vid.get(vid)
                if doc is None:
                    doc = build_publication_doc(
                        publication_id=f"legacy-parking-{vid}",
                        pass_id="legacy",
                        mode="Parking",
                        video_id=vid,
                        clip_names=[],
                        published_at=inv.get("updated_at"),
                    )
                    pubs_by_vid[vid] = doc
                doc["clips"].append(
                    {"name": safe_clip_name(clip_name), "camera": camera, "mode": "Parking"}
                )
    return list(pubs_by_vid.values())


def _parse_wall_start(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T")[:19])


def _clip_in_wall_interval(name: str, wall_start: datetime, wall_end: datetime) -> bool:
    ts = _clip_start(name)
    if ts is None:
        return False
    return wall_start <= ts <= wall_end


def _clips_from_merged_state(
    seventy: Path,
    mode: str,
    part: dict[str, Any],
    probe: dict[str, float],
    card_root: Path,
    *,
    tolerant: bool = False,
) -> tuple[list[tuple[str, str]], list[str]]:
    disputed: list[str] = []
    trip_ids = set(part.get("trip_indices") or [])
    if not trip_ids:
        return [], ["no trip_indices"]
    state_path = seventy / "import" / f"import_{mode}.state.json"
    if not state_path.is_file():
        return [], ["missing import state"]
    state = read_json(state_path)
    clip_rows: list[tuple[str, str]] = []
    for key, meta in (state.get("files") or {}).items():
        if meta.get("status") != "merged" or "last_clip" not in meta:
            continue
        if meta.get("session_index") not in trip_ids:
            continue
        norm = key.replace("\\", "/")
        if not norm.startswith(f"{mode}/"):
            continue
        cam = "Front" if "/Front/" in norm or norm.endswith("_F.mp4") else "Back"
        m = re.search(r"(\d{8})-(\d{6})", norm)
        if not m:
            disputed.append(f"bad merge key {key}")
            continue
        start = _parse_stamp(m.group(1) + "-" + m.group(2))
        last = meta["last_clip"]
        first_name = meta.get("first_clip") or meta.get("last_clip")
        folder = card_root / mode / cam
        if folder.is_dir():
            for entry in sorted(folder.iterdir(), key=lambda p: p.name):
                ts = _clip_start(entry.name)
                if ts and ts >= start:
                    first_name = entry.name
                    break
        clips, dur = _clips_by_seq_span(card_root, mode, cam, str(first_name), last, probe)
        if not clips:
            disputed.append(f"{key}: no clips by seq span")
            continue
        expected_n = int(meta.get("clip_count") or 0)
        if expected_n and len(clips) != expected_n:
            msg = f"{key}: clips {len(clips)} != {expected_n}"
            if tolerant and clips:
                disputed.append(f"warn {msg}")
            else:
                disputed.append(msg)
                continue
        expected = float(meta.get("expected_duration_sec") or 0)
        if expected and abs(dur - expected) > max(5.0, expected * 0.02):
            msg = f"{key}: dur {dur:.1f} != {expected:.1f}"
            if tolerant and clips:
                disputed.append(f"warn {msg}")
            else:
                disputed.append(msg)
                continue
        clip_rows.extend((n, cam) for n in clips)
    return clip_rows, disputed


def _publish_parts(
    seventy: Path,
    mode: str,
    probe: dict[str, float],
    card_root: Path,
    *,
    tolerant: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    disputed: list[str] = []
    pubs: list[dict[str, Any]] = []
    publish_path = seventy / "publish" / f"publish_{mode}.state.json"
    if not publish_path.is_file():
        disputed.append(f"missing publish state for {mode}")
        return pubs, disputed

    publish = read_json(publish_path)

    for part in publish.get("parts") or []:
        if not part.get("uploaded") or not part.get("video_id"):
            continue
        vid = part["video_id"]
        wall = part.get("wall_start")
        duration = float(part.get("duration_sec") or 0)
        if not wall or duration <= 0:
            disputed.append(f"{mode} part video_id={vid}: missing wall/duration")
            continue
        start = _parse_wall_start(str(wall))
        end = start + __import__("datetime").timedelta(seconds=duration)
        interval_rows: list[tuple[str, str]] = []
        for cam in ("Front", "Back"):
            clips, _dur = _clips_in_interval(
                card_root, mode, start, end, cam, probe, allow_probe_only=True
            )
            interval_rows.extend((n, cam) for n in clips)
        merge_rows, merge_disputed = _clips_from_merged_state(
            seventy, mode, part, probe, card_root, tolerant=tolerant
        )
        merge_rows = [
            row for row in merge_rows if _clip_in_wall_interval(row[0], start, end)
        ]
        merge_warned = any(d.startswith("warn ") for d in merge_disputed)
        if merge_rows and not merge_warned:
            clip_rows = merge_rows
            disputed.extend(merge_disputed)
        else:
            clip_rows = interval_rows
            for line in merge_disputed:
                disputed.append(f"warn {line}" if not line.startswith("warn ") else line)
        if not clip_rows:
            disputed.append(f"{mode} part video_id={vid}: no clips resolved")
            continue
        uniq: dict[tuple[str, str], None] = {}
        for row in clip_rows:
            uniq[row] = None
        pubs.append(
            build_publication_doc(
                publication_id=f"legacy-{mode.lower()}-{vid}",
                pass_id="legacy",
                mode=mode,
                video_id=vid,
                clip_names=list(uniq.keys()),
                published_at=publish.get("updated_at"),
            )
        )
    return pubs, disputed


def preview_legacy_import(
    card_root: Path,
    *,
    probe_cache: Path,
    tolerant: bool = False,
) -> LegacyImportPreview:
    seventy = card_root / ".70mai"
    if not seventy.is_dir():
        raise RegistryError(f"No .70mai on card: {card_root}")
    probe = load_probe_cache(probe_cache)
    disputed: list[str] = []
    pubs: list[dict[str, Any]] = []
    pubs.extend(_parking_from_inventory(seventy))
    for mode in ("Event", "Normal"):
        part_pubs, part_disputed = _publish_parts(
            seventy, mode, probe, card_root, tolerant=tolerant
        )
        pubs.extend(part_pubs)
        disputed.extend(part_disputed)
    clip_count = sum(len(p.get("clips") or []) for p in pubs)
    return LegacyImportPreview(publications=pubs, disputed=disputed, clip_count=clip_count)


def _blocking_disputes(disputed: list[str], *, tolerant: bool) -> list[str]:
    if tolerant:
        return [d for d in disputed if not d.startswith("warn ") and "no clips" in d]
    return [d for d in disputed if not d.startswith("warn ")]


def run_legacy_import(
    repo: Path,
    card_root: Path,
    *,
    probe_cache: Path,
    dry_run: bool = False,
    tolerant: bool = False,
) -> LegacyImportPreview:
    pull_ff_only(repo)
    preview = preview_legacy_import(card_root, probe_cache=probe_cache, tolerant=tolerant)
    blocking = _blocking_disputes(preview.disputed, tolerant=tolerant)
    if blocking:
        raise RegistryError("Legacy import disputed:\n" + "\n".join(blocking[:30]))
    if dry_run:
        return preview
    if not is_initialized(repo):
        from autopilot.registry import init_registry

        init_registry(repo)
    from autopilot.registry import publication_path

    existing = load_published_clip_names(repo)
    for doc in preview.publications:
        names = {c["name"] for c in doc.get("clips") or []}
        pub_path = publication_path(repo, str(doc["publication_id"]))
        if pub_path.is_file():
            old = read_json(pub_path)
            old_names = {c["name"] for c in old.get("clips") or []}
            if old_names == names:
                existing |= names
                continue
        elif names <= existing:
            continue
        commit_publication(repo, doc)
        existing |= names
    return preview