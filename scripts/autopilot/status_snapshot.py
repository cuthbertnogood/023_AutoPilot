"""Build live API snapshot for the web panel."""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from autopilot.harvest import enrich_harvest_eject
from autopilot.planner import PassManifest, load_manifest, manifest_from_dict
from autopilot.io_util import read_json

PIPELINE_STAGES = ("harvest", "drain", "encode", "concat", "upload", "registry")


def parse_ffmpeg_progress_out_time_ms(line: str) -> int | None:
    line = line.strip()
    if not line.startswith("out_time_ms="):
        return None
    val = line.split("=", 1)[1].strip()
    if val in ("N/A", ""):
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_ffmpeg_progress_field(line: str) -> tuple[str, str] | None:
    """Parse key=value lines from ffmpeg -progress output."""
    line = line.strip()
    if "=" not in line or line.startswith("progress="):
        return None
    key, val = line.split("=", 1)
    key = key.strip()
    val = val.strip()
    if key in (
        "out_time_ms",
        "fps",
        "speed",
        "bitrate",
        "dup_frames",
        "drop_frames",
        "total_size",
    ):
        return key, val
    return None


def _worker_pid(pass_dir: Path) -> int | None:
    for name in (".pass.lock", "worker.pid"):
        path = pass_dir / name
        if not path.is_file():
            continue
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            return pid
        except (ProcessLookupError, ValueError, OSError):
            continue
    return None


def _active_part(pass_dir: Path) -> tuple[str | None, int]:
    seg_dir = pass_dir / "segments"
    if not seg_dir.is_dir():
        return None, 0
    parts = sorted(seg_dir.glob("*.part.mp4"), key=lambda p: p.stat().st_mtime)
    if not parts:
        return None, 0
    part = parts[-1]
    seg_id = part.name[: -len(".part.mp4")]
    return seg_id, part.stat().st_size


def load_pass_manifest(pass_dir: Path) -> PassManifest | None:
    man = pass_dir / "manifest.json"
    if not man.is_file():
        return None
    stat = pass_dir / "status.json"
    if stat.is_file() and man.stat().st_mtime >= stat.stat().st_mtime:
        return load_manifest(pass_dir)
    if stat.is_file():
        return manifest_from_dict(read_json(stat))
    return load_manifest(pass_dir)


def _find_active_publication(manifest: PassManifest) -> Any | None:
    for pub in manifest.publications:
        if pub.upload_status == "done" and pub.video_id:
            continue
        return pub
    return manifest.publications[-1] if manifest.publications else None


def _infer_progress(
    pass_dir: Path,
    manifest: PassManifest,
    *,
    progress: dict[str, Any],
) -> dict[str, Any]:
    out = dict(progress or {})
    if manifest.phase != "running":
        return out
    part_id, part_bytes = _active_part(pass_dir)
    pub = _find_active_publication(manifest)
    if part_id and pub:
        out.setdefault("stage", "encode")
        out["segment_id"] = part_id
        out["mode"] = pub.mode
        out["publication_index"] = pub.index
        total = len(pub.segments)
        done = sum(1 for s in pub.segments if s.status == "done")
        try:
            idx = next(i for i, s in enumerate(pub.segments) if s.id == part_id)
        except StopIteration:
            idx = done
        out["segment_index"] = idx + 1
        out["segments_total"] = total
        out["segments_done"] = done
        if part_bytes and pub.estimated_bytes and total:
            seg_est = pub.estimated_bytes / total
            if seg_est > 0:
                out.setdefault("pct", min(99, int(part_bytes / seg_est * 100)))
        out["part_bytes"] = part_bytes
    elif pub and not out.get("stage"):
        done = sum(1 for s in pub.segments if s.status == "done")
        if done < len(pub.segments):
            out["stage"] = "encode"
        elif not (pass_dir / pub.output_rel).is_file():
            out["stage"] = "concat"
        elif pub.upload_status != "done":
            out["stage"] = "upload"
        out.setdefault("mode", pub.mode)
        out.setdefault("publication_index", pub.index)
    return out


def _pipeline_nodes(
    progress: dict[str, Any],
    phase: str | None,
    *,
    card_ejectable: bool = False,
    drain_complete: bool = False,
) -> list[dict[str, Any]]:
    stage = str(progress.get("stage") or "")
    if phase not in ("running", "planned"):
        stage = ""
    later = ("encode", "concat", "upload", "registry")
    order = list(PIPELINE_STAGES)
    active_idx = order.index(stage) if stage in order else -1
    nodes = []
    for i, name in enumerate(order):
        if phase == "done":
            state = "done"
        elif phase == "stopped":
            state = "wait"
        elif name == "harvest":
            if card_ejectable or stage in later:
                state = "done"
            elif stage == "harvest":
                state = "active"
            else:
                state = "wait"
        elif name == "drain":
            if drain_complete or stage in ("concat", "upload", "registry"):
                state = "done"
            elif stage in ("harvest", "drain", "encode"):
                state = "active"
            else:
                state = "wait"
        elif active_idx < 0:
            state = "wait"
        elif i < active_idx:
            state = "done"
        elif i == active_idx:
            state = "active"
        else:
            state = "wait"
        nodes.append({"id": name, "state": state})
    return nodes


_ENCODE_DONE_RE = re.compile(r"encode done \S+ in (\d+)s")
_UPLOAD_START_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) Uploading:")


def _birth_or_mtime(path: Path) -> float | None:
    if not path.is_file():
        return None
    st = path.stat()
    birth = getattr(st, "st_birthtime", None)
    return float(birth or st.st_mtime)


def _parse_local_ts(text: str) -> float | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def _per_hour_s(wall_s: float | None, content_s: float | None) -> float | None:
    if wall_s is None or content_s is None or content_s <= 1:
        return None
    return wall_s / content_s * 3600.0


def timing_stats(
    pass_dir: Path,
    manifest: PassManifest,
    progress: dict[str, Any],
    *,
    now: float,
) -> dict[str, Any]:
    log_path = pass_dir / "worker.log"
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    start = _birth_or_mtime(log_path) or _birth_or_mtime(pass_dir / ".pass.lock")
    content_s = sum(p.duration_s for p in manifest.publications)
    encode_logged = sum(int(m.group(1)) for m in _ENCODE_DONE_RE.finditer(log_text))
    done_content = 0.0
    encoding_dur = 0.0
    for pub in manifest.publications:
        for seg in pub.segments:
            if seg.status == "done":
                done_content += seg.duration_s
            elif progress.get("segment_id") == seg.id:
                encoding_dur = seg.duration_s
    stage = str(progress.get("stage") or "")
    encoded_content = done_content
    if stage == "encode" and encoding_dur:
        encoded_content += encoding_dur * min(99, int(progress.get("pct") or 0)) / 100.0

    out_ready: float | None = None
    out_bytes = 0
    for pub in manifest.publications:
        out = pass_dir / pub.output_rel
        if out.is_file():
            mt = out.stat().st_mtime
            out_ready = mt if out_ready is None else max(out_ready, mt)
            out_bytes += out.stat().st_size

    ssd_wall: float | None = None
    if start is not None:
        ssd_end = out_ready if out_ready is not None else now
        ssd_wall = max(0.0, ssd_end - start)
    ssd_content = content_s if out_ready is not None else encoded_content

    upload_start: float | None = None
    for line in log_text.splitlines():
        m = _UPLOAD_START_RE.match(line.strip())
        if m:
            upload_start = _parse_local_ts(m.group(1))
            break
    upload_done = all(p.upload_status == "done" and p.video_id for p in manifest.publications)
    upload_wall: float | None = None
    if upload_start is not None:
        upload_wall = max(0.0, (now if not upload_done else (progress.get("updated_at") or now)) - upload_start)
        if upload_done and out_ready is not None:
            upload_wall = max(upload_wall, 0.0)
    upload_eta: float | None = None
    bytes_done = float(progress.get("bytes_done") or 0)
    bytes_total = float(progress.get("bytes_total") or out_bytes or 0)
    mbps = float(progress.get("mbps") or 0)
    if stage == "upload" and mbps > 0 and bytes_total > bytes_done:
        upload_eta = (bytes_total - bytes_done) / (mbps * 1024 * 1024)
    upload_wall_est = None
    if upload_wall is not None:
        upload_wall_est = upload_wall + (upload_eta or 0.0)

    elapsed = (now - start) if start is not None else None
    return {
        "started_at": start,
        "elapsed_s": round(elapsed, 1) if elapsed is not None else None,
        "content_s": round(content_s, 1),
        "ssd": {
            "wall_s": round(ssd_wall, 1) if ssd_wall is not None else None,
            "encode_logged_s": encode_logged or None,
            "ready": out_ready is not None,
            "content_s": round(ssd_content, 1) if ssd_content else None,
            "per_hour_s": round(v, 1) if (v := _per_hour_s(ssd_wall, ssd_content or content_s)) else None,
        },
        "youtube": {
            "wall_s": round(upload_wall, 1) if upload_wall is not None else None,
            "eta_s": round(upload_eta, 1) if upload_eta is not None else None,
            "done": upload_done,
            "bytes_done": int(bytes_done) if bytes_done else None,
            "bytes_total": int(bytes_total) if bytes_total else None,
            "mbps": mbps or None,
            "per_hour_s": round(v, 1)
            if (v := _per_hour_s(upload_wall_est if not upload_done else upload_wall, content_s))
            else None,
        },
    }


def _tail_log(pass_dir: Path, *, max_lines: int = 48) -> list[str]:
    path = pass_dir / "worker.log"
    if not path.is_file() or path.stat().st_size == 0:
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines[-max_lines:]


def publication_rows(manifest: PassManifest, *, active_segment_id: str | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in manifest.publications:
        segs = []
        for s in p.segments:
            st = s.status
            if active_segment_id and s.id == active_segment_id:
                st = "encoding"
            segs.append(
                {
                    "id": s.id,
                    "status": st,
                    "duration_s": s.duration_s,
                    "trip_index": s.trip_index,
                }
            )
        rows.append(
            {
                "index": p.index,
                "mode": p.mode,
                "title": p.title,
                "duration_s": p.duration_s,
                "estimated_bytes": p.estimated_bytes,
                "chapters_count": len(p.chapters),
                "chapters": [
                    {"label": c.label, "offset_s": c.offset_s, "trip_index": c.trip_index}
                    for c in p.chapters
                ],
                "upload_status": p.upload_status,
                "video_id": p.video_id,
                "segments_total": len(p.segments),
                "segments_done": sum(1 for s in p.segments if s.status == "done"),
                "segments": segs,
            }
        )
    return rows


def build_snapshot(
    pass_dir: Path | None,
    manifest: PassManifest | None,
    env: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    ts = now if now is not None else time.time()
    if not manifest or not pass_dir:
        return {
            "env": env,
            "pass_id": None,
            "phase": None,
            "status": None,
            "card_ejectable": False,
            "harvest": {},
            "worker": {},
            "progress": {},
            "pipeline": {"nodes": []},
            "publications": [],
            "bad_clips": [],
            "log_tail": [],
            "stats": {},
            "ts": ts,
        }

    man_path = pass_dir / "manifest.json"
    man_mtime = man_path.stat().st_mtime if man_path.is_file() else ts
    pid = _worker_pid(pass_dir)
    progress = _infer_progress(pass_dir, manifest, progress=dict(manifest.progress or {}))
    part_id, _ = _active_part(pass_dir)
    stale = False
    if manifest.phase == "running" and pid and (ts - man_mtime) > 120 and not progress.get("updated_at"):
        stale = True

    worker: dict[str, Any] = {"pid": pid, "alive": bool(pid)}
    if pid:
        worker["pid"] = pid

    status_raw: dict[str, Any] = {}
    stat_path = pass_dir / "status.json"
    if stat_path.is_file():
        try:
            loaded = read_json(stat_path)
            if isinstance(loaded, dict):
                status_raw = loaded
        except (OSError, ValueError):
            status_raw = {}
    harvest = status_raw.get("harvest") if isinstance(status_raw.get("harvest"), dict) else {}
    if harvest:
        harvest = enrich_harvest_eject(harvest)
    card_ejectable = bool(status_raw.get("card_ejectable") or harvest.get("card_ejectable"))
    drain_complete = bool(harvest.get("drain_complete"))
    pass_status = str(status_raw.get("status") or progress.get("stage") or manifest.phase)

    return {
        "env": env,
        "pass_id": manifest.pass_id,
        "phase": manifest.phase,
        "status": pass_status,
        "card_ejectable": card_ejectable,
        "harvest": harvest,
        "profile": manifest.profile,
        "privacy": manifest.privacy,
        "bitrate": manifest.bitrate,
        "worker": worker,
        "manifest_updated_at": man_mtime,
        "progress": progress,
        "pipeline": {
            "nodes": _pipeline_nodes(
                progress,
                manifest.phase,
                card_ejectable=card_ejectable,
                drain_complete=drain_complete,
            )
        },
        "publications": publication_rows(manifest, active_segment_id=part_id),
        "bad_clips": list(manifest.bad_clips),
        "log_tail": _tail_log(pass_dir),
        "stats": timing_stats(pass_dir, manifest, progress, now=ts),
        "stale_warning": stale,
        "ts": ts,
    }

