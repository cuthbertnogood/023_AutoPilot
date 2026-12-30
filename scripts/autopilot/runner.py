"""Pass worker: encode, concat, upload, registry."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from autopilot.encode import (
    concat_publication,
    encode_segment,
    slots_for_segment,
    verify_publication,
    verify_segment,
)
from autopilot.io_util import atomic_write_json
from autopilot.planner import (
    PassManifest,
    load_manifest,
    manifest_pass_dir,
    manifest_to_dict,
    plan_pass,
    write_manifest,
)
from autopilot.registry import (
    RegistryError,
    build_publication_doc,
    commit_publication,
    has_unpushed_commits,
    is_initialized,
    load_published_clip_names,
    pull_ff_only,
    push_pending,
)
from autopilot.timeline import (
    build_slots,
    list_mode_clips,
    pair_clips,
    probe_clips,
    trips_for_mode,
)
from autopilot.youtube import build_description, upload_publication
from autopilot_paths import (
    autopilot_registry_clone,
    configured_passes_dir,
    require_media_root_mounted,
    sd_card_mount,
)

LOCK_NAME = ".pass.lock"
STATUS_NAME = "status.json"
STOP_NAME = ".stop"
WORKER_PID = "worker.pid"


class PassRunnerError(RuntimeError):
    pass


def pass_dir_for(pass_id: str) -> Path:
    return manifest_pass_dir(configured_passes_dir(), pass_id)


def _status_path(pass_dir: Path) -> Path:
    return pass_dir / STATUS_NAME


def write_status(pass_dir: Path, manifest: PassManifest, extra: dict[str, Any] | None = None) -> None:
    data = manifest_to_dict(manifest)
    data["worker"] = extra or {}
    atomic_write_json(_status_path(pass_dir), data)


def persist_pass(pass_dir: Path, manifest: PassManifest, *, worker_pid: int | None = None) -> None:
    write_manifest(manifest, pass_dir)
    pid = worker_pid if worker_pid is not None else os.getpid()
    write_status(pass_dir, manifest, {"pid": pid})


def _log_worker(msg: str) -> None:
    print(msg, flush=True)


def _touch_progress(manifest: PassManifest, **fields: Any) -> None:
    manifest.progress = {**(manifest.progress or {}), **fields, "updated_at": time.time()}


def sd_mounted() -> Path:
    mount = Path(sd_card_mount())
    if not mount.is_dir():
        raise PassRunnerError(f"SD card not mounted: {mount}")
    return mount


def acquire_lock(pass_dir: Path) -> None:
    lock = pass_dir / LOCK_NAME
    if lock.is_file():
        try:
            old = int(lock.read_text(encoding="utf-8").strip())
            os.kill(old, 0)
            raise PassRunnerError(f"Pass already locked: {pass_dir}")
        except ProcessLookupError:
            lock.unlink(missing_ok=True)
        except ValueError:
            lock.unlink(missing_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")


def release_lock(pass_dir: Path) -> None:
    (pass_dir / LOCK_NAME).unlink(missing_ok=True)


def request_stop(pass_dir: Path) -> None:
    (pass_dir / STOP_NAME).touch()


def stop_requested(pass_dir: Path) -> bool:
    return (pass_dir / STOP_NAME).is_file()


def _parse_modes(raw: str | None) -> tuple[str, ...] | None:
    if not raw:
        return None
    parts = tuple(m.strip() for m in raw.split(",") if m.strip())
    return parts or None


def prepare_plan(
    *,
    pass_id: str | None,
    profile: str,
    privacy: str,
    skip_disk_check: bool = False,
    modes: tuple[str, ...] | None = None,
    max_trips: int = 0,
) -> PassManifest:
    require_media_root_mounted()
    card = sd_mounted()
    repo = autopilot_registry_clone()
    pull_ff_only(repo)
    if has_unpushed_commits(repo):
        raise PassRunnerError("Registry has unpushed commits — push or reconcile before planning")
    if not is_initialized(repo):
        raise PassRunnerError("Registry not initialized — run import-legacy first")
    published = load_published_clip_names(repo)
    manifest = plan_pass(
        card,
        published,
        pass_id=pass_id,
        profile=profile,
        privacy=privacy,
        modes=modes,
        max_trips=max_trips,
    )
    if not manifest.publications:
        raise PassRunnerError("No unpublished clips — nothing to plan")
    pass_dir = pass_dir_for(manifest.pass_id)
    if not skip_disk_check:
        from autopilot.planner import check_free_space

        check_free_space(pass_dir, manifest)
    write_manifest(manifest, pass_dir)
    write_status(pass_dir, manifest)
    return manifest


def _mask_published_clips(slots: list, published: set[str]) -> list:
    from dataclasses import replace

    from autopilot.timeline import Slot

    out: list[Slot] = []
    for s in slots:
        front = s.front if not (s.front and s.front.name in published) else None
        back = s.back if not (s.back and s.back.name in published) else None
        out.append(replace(s, front=front, back=back))
    return out


def _slots_by_mode(card_root: Path, mode: str, published: set[str]) -> list:
    from autopilot.planner import _filter_slots

    clips = list_mode_clips(card_root, mode)
    probe_clips(clips)
    pairs = pair_clips(clips)
    slots = build_slots(pairs, mode=mode)
    slots = _filter_slots(slots, published)
    return _mask_published_clips(slots, published)


def _clip_names_from_slots(slots) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for s in slots:
        if s.front:
            row = (s.front.name, "Front")
            if row not in seen:
                rows.append(row)
                seen.add(row)
        if s.back:
            row = (s.back.name, "Back")
            if row not in seen:
                rows.append(row)
                seen.add(row)
    return rows


def run_pass(pass_id: str, *, resume: bool = True) -> None:
    require_media_root_mounted()
    pass_dir = pass_dir_for(pass_id)
    if not (pass_dir / "manifest.json").is_file():
        raise PassRunnerError(f"No manifest for pass {pass_id}")
    manifest = load_manifest(pass_dir)
    card = Path(manifest.card_root)
    if not card.is_dir():
        raise PassRunnerError(f"Card path missing: {card}")
    repo = autopilot_registry_clone()
    pull_ff_only(repo)
    published = load_published_clip_names(repo)
    acquire_lock(pass_dir)
    caffeinate: subprocess.Popen[Any] | None = None
    try:
        caffeinate = subprocess.Popen(
            ["caffeinate", "-dims", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        manifest.phase = "running"
        persist_pass(pass_dir, manifest, worker_pid=os.getpid())
        _log_worker(f"pass {pass_id} running pid={os.getpid()}")
        slots_cache: dict[str, list] = {}
        for mode in ("Normal", "Event", "Parking"):
            if any(p.mode == mode for p in manifest.publications):
                slots_cache[mode] = _slots_by_mode(card, mode, published)
        for pub in manifest.publications:
            if stop_requested(pass_dir):
                manifest.phase = "stopped"
                persist_pass(pass_dir, manifest)
                return
            if resume and pub.upload_status == "done" and pub.video_id:
                continue
            fps = manifest.fps_by_mode.get(pub.mode, 25)
            seg_paths: list[Path] = []
            seg_total = len(pub.segments)
            for seg_i, seg in enumerate(pub.segments, start=1):
                if stop_requested(pass_dir):
                    break
                if seg.status == "done" and (pass_dir / seg.path).is_file():
                    seg_paths.append(pass_dir / seg.path)
                    continue
                slots = slots_for_segment(slots_cache[pub.mode], seg)
                t0 = time.perf_counter()

                def _encode_progress(pct: int, elapsed: float, *, _seg=seg, _i=seg_i) -> None:
                    eta = (elapsed / max(pct, 1)) * (100 - pct) if pct else 0
                    _touch_progress(
                        manifest,
                        stage="encode",
                        mode=pub.mode,
                        publication_index=pub.index,
                        segment_id=_seg.id,
                        segment_index=_i,
                        segments_total=seg_total,
                        segments_done=sum(1 for s in pub.segments if s.status == "done"),
                        pct=pct,
                        elapsed_s=round(elapsed, 1),
                        eta_s=round(eta, 1),
                    )
                    persist_pass(pass_dir, manifest)

                _touch_progress(
                    manifest,
                    stage="encode",
                    mode=pub.mode,
                    publication_index=pub.index,
                    segment_id=seg.id,
                    segment_index=seg_i,
                    segments_total=seg_total,
                    segments_done=sum(1 for s in pub.segments if s.status == "done"),
                    pct=0,
                    elapsed_s=0,
                    eta_s=None,
                )
                _log_worker(f"encode {pub.mode} seg {seg_i}/{seg_total} {seg.id}")
                persist_pass(pass_dir, manifest)
                try:
                    seg_metrics: dict[str, Any] = {}
                    encode_segment(
                        slots,
                        pass_dir / seg.path,
                        fps=fps,
                        bitrate=manifest.bitrate,
                        on_progress=_encode_progress,
                        metrics=seg_metrics,
                        input_source="sd",
                    )
                    verify_segment(seg, pass_dir / seg.path, fps)
                    seg.status = "done"
                except RuntimeError as exc:
                    bad = _diagnose_bad_clip(slots, exc)
                    if bad:
                        manifest.bad_clips.append(bad)
                        published.add(bad)
                        slots_cache[pub.mode] = _slots_by_mode(card, pub.mode, published)
                        manifest = _replan_pub(manifest, pub.mode, card, published, profile=manifest.profile)
                        persist_pass(pass_dir, manifest)
                        raise PassRunnerError(f"Bad clip {bad}, replan required") from exc
                    raise
                seg_paths.append(pass_dir / seg.path)
                done_s = time.perf_counter() - t0
                _log_worker(f"encode done {seg.id} in {done_s:.0f}s")
                if seg_metrics:
                    _log_worker(
                        "encode stats "
                        + seg.id
                        + " "
                        + json.dumps(seg_metrics, ensure_ascii=False, sort_keys=True)
                    )
                persist_pass(pass_dir, manifest)
            if stop_requested(pass_dir):
                break
            out_path = pass_dir / pub.output_rel
            if not out_path.is_file() or pub.upload_status != "done":
                _touch_progress(
                    manifest,
                    stage="concat",
                    mode=pub.mode,
                    publication_index=pub.index,
                    pct=0,
                    detail=str(pub.output_rel),
                )
                _log_worker(f"concat {pub.mode} -> {pub.output_rel}")
                persist_pass(pass_dir, manifest)
                concat_publication(seg_paths, out_path)
                verify_publication(manifest, pub.mode, pub.index, out_path)
                _touch_progress(manifest, stage="concat", pct=100)
                persist_pass(pass_dir, manifest)
            session_key = f"{manifest.pass_id}_{pub.mode}_{pub.index}"
            desc = build_description(
                pass_id=manifest.pass_id,
                mode=pub.mode,
                publication_index=pub.index,
                chapters=[{"offset_s": c.offset_s, "label": c.label} for c in pub.chapters],
            )
            if pub.upload_status != "done" or not pub.video_id:
                upload_t0 = time.perf_counter()
                size_bytes = out_path.stat().st_size if out_path.is_file() else 0

                def _upload_progress(*args: Any) -> None:
                    if len(args) == 1:
                        pct, offset, total = int(args[0]), 0, size_bytes
                    else:
                        pct, offset, total = int(args[0]), int(args[1]), int(args[2])
                    elapsed = time.perf_counter() - upload_t0
                    mbs = (offset / (1024**2)) / elapsed if elapsed > 0 else 0
                    eta = (elapsed / max(pct, 1)) * (100 - pct) if pct else 0
                    _touch_progress(
                        manifest,
                        stage="upload",
                        mode=pub.mode,
                        publication_index=pub.index,
                        pct=pct,
                        bytes_done=offset,
                        bytes_total=total or size_bytes,
                        mbps=round(mbs, 2),
                        elapsed_s=round(elapsed, 1),
                        eta_s=round(eta, 1),
                        title=pub.title,
                    )
                    persist_pass(pass_dir, manifest)

                _touch_progress(
                    manifest,
                    stage="upload",
                    mode=pub.mode,
                    publication_index=pub.index,
                    pct=0,
                    bytes_total=size_bytes,
                    title=pub.title,
                )
                _log_worker(f"upload {pub.mode} {pub.title}")
                persist_pass(pass_dir, manifest)
                vid = upload_publication(
                    out_path,
                    title=pub.title,
                    description=desc,
                    privacy=manifest.privacy,
                    session_key=session_key,
                    session_store=manifest.upload_sessions,
                    resume=resume,
                    on_progress=_upload_progress,
                )
                pub.video_id = vid
                pub.upload_status = "done"
                clip_rows = _clip_names_for_publication(slots_cache[pub.mode], pub)
                _touch_progress(
                    manifest,
                    stage="registry",
                    mode=pub.mode,
                    publication_index=pub.index,
                    pct=0,
                    video_id=vid,
                )
                _log_worker(f"registry commit {pub.mode} {vid}")
                persist_pass(pass_dir, manifest)
                doc = build_publication_doc(
                    publication_id=f"{manifest.pass_id}-{pub.mode.lower()}-{pub.index:02d}",
                    pass_id=manifest.pass_id,
                    mode=pub.mode,
                    video_id=vid,
                    clip_names=clip_rows,
                )
                commit_publication(repo, doc)
                _touch_progress(manifest, stage="registry", pct=100, video_id=vid)
                persist_pass(pass_dir, manifest)
            for seg in pub.segments:
                seg_path = pass_dir / seg.path
                seg_path.unlink(missing_ok=True)
            if out_path.is_file():
                out_path.unlink(missing_ok=True)
        push_pending(repo)
        manifest.phase = "done"
        _touch_progress(manifest, stage="registry", pct=100)
        persist_pass(pass_dir, manifest)
        _log_worker(f"pass {pass_id} done")
        import shutil

        shutil.rmtree(pass_dir, ignore_errors=True)
    finally:
        release_lock(pass_dir)
        if caffeinate:
            caffeinate.terminate()


def _clip_names_for_publication(all_slots, pub) -> list[tuple[str, str]]:
    idxs = set()
    for seg in pub.segments:
        for s in all_slots:
            if seg.slot_start <= s.index <= seg.slot_end:
                idxs.add(s.index)
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for s in all_slots:
        if s.index not in idxs:
            continue
        if s.front and s.front.name:
            row = (s.front.name, "Front")
            if row not in seen:
                rows.append(row)
                seen.add(row)
        if s.back and s.back.name:
            row = (s.back.name, "Back")
            if row not in seen:
                rows.append(row)
                seen.add(row)
    return rows


def _diagnose_bad_clip(slots, exc: Exception) -> str | None:
    msg = str(exc).lower()
    if "invalid data" not in msg and "error" not in msg:
        return None
    for s in slots:
        for clip in (s.front, s.back):
            if clip:
                return clip.name
    return None


def _replan_pub(manifest, mode, card, published, profile):
    pubs_other = [p for p in manifest.publications if p.mode != mode]
    from autopilot.planner import _split_publications

    slots = _slots_by_mode(card, mode, published)
    trips = trips_for_mode(slots, mode)
    new_pubs = _split_publications(mode, slots, trips, profile=profile, pass_id=manifest.pass_id)
    manifest.publications = sorted(pubs_other + new_pubs, key=lambda p: (p.mode, p.index))
    return manifest


def _worker_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def find_running_worker_pass() -> str | None:
    root = configured_passes_dir()
    if not root.is_dir():
        return None
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        lock = child / LOCK_NAME
        if not lock.is_file():
            continue
        try:
            pid = int(lock.read_text(encoding="utf-8").strip())
        except ValueError:
            continue
        if _worker_pid_alive(pid):
            return child.name
    return None


def spawn_worker(pass_id: str, *, resume: bool = True) -> int:
    other = find_running_worker_pass()
    if other and other != pass_id:
        raise PassRunnerError(f"Another pass worker is running: {other}")
    pass_dir = pass_dir_for(pass_id)
    log_path = pass_dir / "worker.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve().parents[1] / "autopilot_cli.py"),
        "run-worker",
        "--pass-id",
        pass_id,
    ]
    if not resume:
        cmd.append("--no-resume")
    with open(log_path, "ab") as logf:
        proc = subprocess.Popen(
            cmd,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    (pass_dir / WORKER_PID).write_text(str(proc.pid), encoding="utf-8")
    return proc.pid


def check_environment() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        require_media_root_mounted()
        out["media_root"] = str(configured_passes_dir().parent)
        usage = os.statvfs(str(configured_passes_dir().parent))
        out["media_free_gb"] = (usage.f_bavail * usage.f_frsize) / (1024**3)
    except OSError as exc:
        out["media_error"] = str(exc)
    try:
        out["sd_card"] = str(sd_mounted())
    except PassRunnerError as exc:
        out["sd_error"] = str(exc)
    repo = autopilot_registry_clone()
    out["registry"] = str(repo)
    out["registry_ok"] = repo.is_dir() and (repo / ".git").is_dir()
    out["registry_initialized"] = is_initialized(repo) if out["registry_ok"] else False
    from autopilot.youtube import check_ready

    ok, detail = check_ready()
    out["youtube_ready"] = ok
    out["youtube_detail"] = detail
    return out