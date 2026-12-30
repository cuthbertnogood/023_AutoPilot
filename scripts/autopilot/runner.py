"""Pass worker: encode, concat, upload, registry."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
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
from autopilot.harvest import (
    HarvestController,
    clips_from_slots,
    input_source_for_slots,
    remap_slots,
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
_PERSIST_LOCK = threading.Lock()
_live_harvest: HarvestController | None = None


class PassRunnerError(RuntimeError):
    pass


def pass_dir_for(pass_id: str) -> Path:
    return manifest_pass_dir(configured_passes_dir(), pass_id)


def _status_path(pass_dir: Path) -> Path:
    return pass_dir / STATUS_NAME


def _pass_status(manifest: PassManifest, harvest: HarvestController | None) -> str:
    if manifest.phase in ("done", "stopped", "planned"):
        return manifest.phase
    stage = str((manifest.progress or {}).get("stage") or "")
    if stage:
        return stage
    if harvest and harvest.index.card_ejectable and not harvest.index.drain_complete:
        return "drain"
    return "running"


def write_status(pass_dir: Path, manifest: PassManifest, extra: dict[str, Any] | None = None) -> None:
    data = manifest_to_dict(manifest)
    extra = dict(extra or {})
    pid = extra.pop("pid", None)
    data["worker"] = {"pid": pid} if pid is not None else extra.pop("worker", {})
    data.update(extra)
    atomic_write_json(_status_path(pass_dir), data)


def persist_pass(pass_dir: Path, manifest: PassManifest, *, worker_pid: int | None = None) -> None:
    pid = worker_pid if worker_pid is not None else os.getpid()
    extra: dict[str, Any] = {"pid": pid}
    harvest = _live_harvest
    extra["status"] = _pass_status(manifest, harvest)
    extra["card_ejectable"] = bool(harvest and harvest.index.card_ejectable)
    if harvest:
        extra["harvest"] = harvest.snapshot()
    with _PERSIST_LOCK:
        write_manifest(manifest, pass_dir)
        write_status(pass_dir, manifest, extra)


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
        from autopilot.harvest import check_data_reserve, spill_dir

        check_free_space(pass_dir, manifest)
        check_data_reserve(spill_dir(manifest.pass_id))
    write_manifest(manifest, pass_dir)
    write_status(pass_dir, manifest, {"status": "planned", "card_ejectable": False})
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


def _slots_for_publications(slots: list, publications, mode: str) -> list:
    wanted: set[int] = set()
    for pub in publications:
        if pub.mode != mode:
            continue
        for seg in pub.segments:
            wanted.update(range(int(seg.slot_start), int(seg.slot_end) + 1))
    if not wanted:
        return []
    return [s for s in slots if s.index in wanted]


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
    global _live_harvest
    require_media_root_mounted()
    pass_dir = pass_dir_for(pass_id)
    if not (pass_dir / "manifest.json").is_file():
        raise PassRunnerError(f"No manifest for pass {pass_id}")
    manifest = load_manifest(pass_dir)
    repo = autopilot_registry_clone()
    pull_ff_only(repo)
    published = load_published_clip_names(repo)
    acquire_lock(pass_dir)
    caffeinate: subprocess.Popen[Any] | None = None
    harvest = HarvestController(
        pass_id,
        pass_dir,
        on_progress=lambda: persist_pass(pass_dir, manifest),
        on_event=_log_worker,
    )
    _live_harvest = harvest
    try:
        caffeinate = subprocess.Popen(
            ["caffeinate", "-dims", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        manifest.phase = "running"
        _touch_progress(manifest, stage="harvest", pct=0)
        persist_pass(pass_dir, manifest, worker_pid=os.getpid())
        _log_worker(f"pass {pass_id} running pid={os.getpid()}")
        slots_cache: dict[str, list] = {}
        modes = [m for m in ("Normal", "Event", "Parking") if any(p.mode == m for p in manifest.publications)]
        if harvest.index.copy_complete and harvest.index.slots_by_mode:
            _log_worker("harvest resume without SD copy")
            harvest.ensure()
            for mode in modes:
                slots_cache[mode] = harvest.slots_for_mode(mode)
        else:
            card = Path(manifest.card_root)
            if not card.is_dir():
                raise PassRunnerError(f"Card path missing: {card}")
            for mode in modes:
                slots_cache[mode] = _slots_for_publications(
                    _slots_by_mode(card, mode, published),
                    manifest.publications,
                    mode,
                )
            harvest.remember_slots(slots_cache)
            planned_clips = []
            for slots in slots_cache.values():
                planned_clips.extend(clips_from_slots(slots))
            if not planned_clips:
                raise PassRunnerError("Plan has no clips to harvest")
            pub_slot_n = sum(
                1 + int(seg.slot_end) - int(seg.slot_start)
                for pub in manifest.publications
                for seg in pub.segments
            )
            if len(slots_cache.get("Normal") or []) + len(slots_cache.get("Event") or []) + len(
                slots_cache.get("Parking") or []
            ) > pub_slot_n:
                raise PassRunnerError(
                    f"Harvest slots exceed plan ({sum(len(s) for s in slots_cache.values())} > {pub_slot_n})"
                )
            _log_worker(f"harvest start files={len(planned_clips)} slots={pub_slot_n}")
            harvest.ensure(planned_clips)
            for mode in modes:
                slots_cache[mode] = remap_slots(slots_cache[mode], harvest.path_for)
        _log_worker(
            "harvest card_ejectable "
            f"wall={harvest.index.time_to_eject_s}s files={len(harvest.index.files)}"
        )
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
                clip_names = [c.name for s in slots for c in (s.front, s.back) if c]
                harvest.mark_in_use(clip_names)
                try:
                    seg_metrics: dict[str, Any] = {}
                    encode_segment(
                        slots,
                        pass_dir / seg.path,
                        fps=fps,
                        bitrate=manifest.bitrate,
                        on_progress=_encode_progress,
                        metrics=seg_metrics,
                        input_source=input_source_for_slots(slots, harvest.spill),
                    )
                    verify_segment(seg, pass_dir / seg.path, fps)
                    seg.status = "done"
                except RuntimeError as exc:
                    bad = _diagnose_bad_clip(slots, exc)
                    if bad:
                        manifest.bad_clips.append(bad)
                        published.add(bad)
                        slots_cache[pub.mode] = _slots_from_harvest_or_card(
                            harvest, pub.mode, published, Path(manifest.card_root)
                        )
                        manifest = _replan_pub(
                            manifest, pub.mode, slots_cache[pub.mode], published, profile=manifest.profile
                        )
                        persist_pass(pass_dir, manifest)
                        raise PassRunnerError(f"Bad clip {bad}, replan required") from exc
                    raise
                finally:
                    harvest.unmark_in_use(clip_names)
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
        harvest.wait_drain()
        harvest.cleanup_spill()
        push_pending(repo)
        manifest.phase = "done"
        _touch_progress(manifest, stage="registry", pct=100)
        persist_pass(pass_dir, manifest)
        _log_worker(f"pass {pass_id} done")
        import shutil

        shutil.rmtree(pass_dir, ignore_errors=True)
    finally:
        _live_harvest = None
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


def _slots_from_harvest_or_card(harvest: HarvestController, mode: str, published: set[str], card: Path):
    if harvest.index.copy_complete and harvest.index.slots_by_mode.get(mode):
        slots = harvest.slots_for_mode(mode)
        from autopilot.planner import _filter_slots

        return _mask_published_clips(_filter_slots(slots, published), published)
    return _slots_by_mode(card, mode, published)


def _replan_pub(manifest, mode, slots, published, profile):
    pubs_other = [p for p in manifest.publications if p.mode != mode]
    from autopilot.planner import _split_publications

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
    if other == pass_id:
        pid = _running_pid_for(pass_id)
        if pid:
            _ensure_watch(pass_id)
            return pid
    pass_dir = pass_dir_for(pass_id)
    if not (pass_dir / "manifest.json").is_file():
        raise PassRunnerError(f"No manifest for pass {pass_id}")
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
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    (pass_dir / WORKER_PID).write_text(str(proc.pid), encoding="utf-8")
    _ensure_watch(pass_id)
    return proc.pid


def _running_pid_for(pass_id: str) -> int | None:
    pass_dir = pass_dir_for(pass_id)
    for name in (LOCK_NAME, WORKER_PID):
        path = pass_dir / name
        if not path.is_file():
            continue
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except ValueError:
            continue
        if _worker_pid_alive(pid):
            return pid
    return None


def _ensure_watch(pass_id: str) -> None:
    if os.environ.get("AUTOPILOT_WATCHING") == "1":
        return
    try:
        from autopilot.supervise import ensure_watch_agent

        ensure_watch_agent(pass_id)
    except Exception as exc:  # noqa: BLE001
        _log_worker(f"watch agent skipped: {exc}")


def watch_pass(pass_id: str, *, interval_s: float = 15.0) -> int:
    """Stay up until the pass is done; respawn the worker if it dies."""
    os.environ["AUTOPILOT_WATCHING"] = "1"
    from autopilot.planner import load_manifest
    from autopilot.supervise import bootout_watch_agent

    pass_dir = pass_dir_for(pass_id)
    while True:
        if not (pass_dir / "manifest.json").is_file():
            bootout_watch_agent()
            return 0
        if stop_requested(pass_dir):
            return 0
        try:
            phase = load_manifest(pass_dir).phase
        except (OSError, ValueError):
            phase = ""
        if phase in ("done", "stopped"):
            bootout_watch_agent()
            return 0
        if not _running_pid_for(pass_id):
            _log_worker(f"watch: worker dead, resume {pass_id}")
            spawn_worker(pass_id, resume=True)
        time.sleep(interval_s)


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