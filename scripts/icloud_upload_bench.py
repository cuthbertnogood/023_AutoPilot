#!/usr/bin/env python3
"""Synthetic file ladder → iCloud BACKUP_V2/ICLOUD_BENCH with upload timing bench."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    DEFAULT_ICLOUD_CACHE_DIR,
    DEFAULT_STATE_DIR,
    FileEntry,
    QUARANTINE_LOCAL_MIN_BYTES,
    copy_and_verify,
    dest_for,
    has_local_bytes,
    icloud_item_upload_info,
    icloud_link_snapshot,
    is_dataless,
    partial_for,
    poll_upload_window,
    read_inventory,
    scan_volumes,
    upload_settled,
    utc_now,
)
from icloud_upload_lifecycle import ensure_upload_worker  # noqa: E402
from kingston_volumes import KINGSTON_VOLUMES  # noqa: E402

BENCH_VOLUME = "ICLOUD_BENCH"
BENCH_SUB = "BENCH"
FIXTURES_DIR = DEFAULT_ICLOUD_CACHE_DIR / "bench_fixtures"
DEFAULT_BENCH_DIR = ROOT / "Output" / "iCloudBench"
KB100 = 100 * 1024
MB100 = 100 * 1024 * 1024
STEP_BYTES = MB100
GEN_CHUNK = 8 * 1024 * 1024
DEFAULT_PER_FILE_TIMEOUT_S = 12 * 3600
STATUS_FLUSH_SEC = 1.0
# Верх лестницы без SSD/inventory: фикстуры только в ~/Library/Caches/.../bench_fixtures/
DEFAULT_BENCH_MAX_BYTES = 3 * 1024**3
# После isUploaded=1 бенч по умолчанию не ждёт brctl evict (на BENCH часто -2008).
DEFAULT_BENCH_AFTER_CLOUD_SEC = float(
    os.environ.get("ICLOUD_BENCH_AFTER_CLOUD_SEC", "30")
)
DEFAULT_BENCH_EVICT_TIMEOUT_S = float(
    os.environ.get("ICLOUD_BENCH_EVICT_TIMEOUT_SEC", str(2 * 3600))
)

_STOP = False


def new_timeline() -> dict[str, Any]:
    return {
        "anchor": "copy_start",
        "prep_s": None,
        "copy_end_s": None,
        "cloud_at_s": None,
        "guaranteed_at_s": None,
        "durations": {
            "copy_s": None,
            "upload_s": None,
            "after_cloud_s": None,
            "total_s": None,
        },
        "live": {
            "now_since_copy_s": None,
            "stage_elapsed_s": None,
            "current_segment": "pending",
            "copy_progress_bytes": 0,
        },
    }


def _round_s(value: float | None) -> float | None:
    if value is None:
        return None
    return round(value, 2)


def finalize_timeline(timeline: dict[str, Any], *, t0: float, done: bool) -> None:
    durations = timeline["durations"]
    copy_end = timeline.get("copy_end_s")
    cloud_at = timeline.get("cloud_at_s")
    guaranteed_at = timeline.get("guaranteed_at_s")
    if copy_end is not None:
        durations["copy_s"] = _round_s(float(copy_end))
    if cloud_at is not None and copy_end is not None:
        durations["upload_s"] = _round_s(float(cloud_at) - float(copy_end))
    if guaranteed_at is not None and cloud_at is not None:
        durations["after_cloud_s"] = _round_s(float(guaranteed_at) - float(cloud_at))
    if guaranteed_at is not None:
        durations["total_s"] = _round_s(float(guaranteed_at))
    elif done:
        now = time.monotonic() - t0
        durations["total_s"] = _round_s(now)
    live = timeline["live"]
    if done:
        live["current_segment"] = "done"
        live["now_since_copy_s"] = durations.get("total_s")
        live["stage_elapsed_s"] = None
    else:
        now = time.monotonic() - t0
        live["now_since_copy_s"] = _round_s(now)
        seg = str(live.get("current_segment") or "upload")
        if seg == "upload" and copy_end is not None:
            live["stage_elapsed_s"] = _round_s(now - float(copy_end))
        elif seg == "after_cloud" and cloud_at is not None:
            live["stage_elapsed_s"] = _round_s(now - float(cloud_at))
        else:
            live["stage_elapsed_s"] = _round_s(now)


def bench_size_ladder(max_bytes: int) -> list[int]:
    if max_bytes <= 0:
        return []
    if max_bytes < KB100:
        return [max_bytes]
    sizes = [KB100]
    if max_bytes <= MB100:
        if max_bytes > KB100:
            sizes.append(max_bytes)
        return sizes
    sizes.append(MB100)
    n = 2 * MB100
    while n < max_bytes:
        sizes.append(n)
        n += STEP_BYTES
    if sizes[-1] != max_bytes:
        sizes.append(max_bytes)
    return sizes


def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KiB"
    if n < 1024**3:
        return f"{n / (1024**2):.1f} MiB"
    return f"{n / (1024**3):.2f} GiB"


def rel_for_size(size: int) -> str:
    return f"{BENCH_SUB}/upload_bench_{size}.bin"


def fixture_path(fixtures_dir: Path, size: int) -> Path:
    return fixtures_dir / f"bench_{size}.bin"


def write_status(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def append_result(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def max_bytes_fixtures_cache(fixtures_dir: Path) -> int:
    best = 0
    if not fixtures_dir.is_dir():
        return 0
    for path in fixtures_dir.glob("bench_*.bin"):
        try:
            best = max(best, path.stat().st_size)
        except OSError:
            continue
    return best


def max_bytes_kingston() -> int | None:
    summary = scan_volumes(KINGSTON_VOLUMES)
    if not summary.files:
        return None
    return max(e.size for e in summary.files)


def resolve_max_bytes(args: argparse.Namespace, fixtures_dir: Path, *, log: Callable[[str], None]) -> tuple[int, str]:
    if args.max_bytes is not None and args.max_bytes > 0:
        return int(args.max_bytes), "cli"
    env_raw = os.environ.get("ICLOUD_BENCH_MAX_BYTES", "").strip()
    if env_raw:
        try:
            n = int(env_raw, 0)
        except ValueError:
            n = 0
        if n > 0:
            log(f"max из ICLOUD_BENCH_MAX_BYTES: {format_bytes(n)}")
            return n, "env:ICLOUD_BENCH_MAX_BYTES"
    state_dir = args.state_dir.resolve()
    if args.max_from_inventory:
        inv_path = state_dir / "inventory.jsonl"
        n = max_bytes_inventory(inv_path)
        if n > 0:
            log(f"max из inventory (SSD-карта): {format_bytes(n)}")
            return n, f"inventory:{inv_path}"
    if args.max_from_manifest:
        n = max_bytes_manifest(state_dir / "manifest.jsonl")
        if n > 0:
            log(f"max из manifest: {format_bytes(n)}")
            return n, "manifest.jsonl"
    if args.scan_kingston:
        scanned = max_bytes_kingston()
        if scanned:
            log(f"max на Kingston (scan): {format_bytes(scanned)}")
            return scanned, "kingston_scan"
    cached = max_bytes_fixtures_cache(fixtures_dir)
    if cached >= DEFAULT_BENCH_MAX_BYTES:
        log(f"в кэше есть фикстура {format_bytes(cached)} (ladder max = default)")
    log(f"max лестницы (кэш только для готовых bench_*.bin): {format_bytes(DEFAULT_BENCH_MAX_BYTES)}")
    return DEFAULT_BENCH_MAX_BYTES, "default_cache"


def max_bytes_manifest(manifest_path: Path) -> int:
    best = 0
    if not manifest_path.is_file():
        return 0
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        best = max(best, int(rec.get("size") or 0))
    return best


def max_bytes_inventory(inventory_path: Path) -> int:
    rows = read_inventory(inventory_path)
    if not rows:
        return 0
    return max(size for _v, _r, size, _pkg in rows)


def generate_fixture(path: Path, size: int, *, log: Callable[[str], None]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size == size:
        h = hashlib.sha256()
        with path.open("rb") as rf:
            while True:
                block = rf.read(GEN_CHUNK)
                if not block:
                    break
                h.update(block)
        return h.hexdigest()
    log(f"генерация {path.name} ({format_bytes(size)})")
    h = hashlib.sha256()
    tmp = path.with_suffix(".part")
    written = 0
    with tmp.open("wb") as wf:
        while written < size:
            chunk = min(GEN_CHUNK, size - written)
            data = os.urandom(chunk)
            wf.write(data)
            h.update(data)
            written += chunk
    tmp.replace(path)
    return h.hexdigest()


def local_disk_bytes(path: Path) -> int:
    if is_dataless(path) and not has_local_bytes(path):
        return 0
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return int(getattr(st, "st_blocks", 0)) * 512


def observe_file(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "logical_bytes": 0,
        "local_bytes": 0,
        "dataless": False,
        "uploaded": None,
        "uploading": None,
        "isz": 0,
    }
    if not path.exists():
        return out
    try:
        st = path.stat()
        out["logical_bytes"] = int(st.st_size)
        out["dataless"] = is_dataless(path)
        out["local_bytes"] = local_disk_bytes(path)
    except OSError:
        pass
    info = icloud_item_upload_info(path)
    if info is not None:
        out["uploaded"] = info[0]
        out["uploading"] = info[1]
        out["isz"] = info[2]
    return out


def pause_check() -> bool:
    return False


def stop_check() -> bool:
    return _STOP


def is_bench_large(size: int) -> bool:
    return size >= QUARANTINE_LOCAL_MIN_BYTES


def entry_for_bench_size(size: int, fixtures_dir: Path) -> FileEntry:
    rel = rel_for_size(size)
    return FileEntry(
        volume=BENCH_VOLUME,
        rel=rel,
        src=fixture_path(fixtures_dir, size),
        size=size,
    )


def prior_guaranteed_large_sizes(files_state: list[dict[str, Any]], idx: int) -> list[int]:
    out: list[int] = []
    for row in files_state[:idx]:
        if row.get("stage") != "guaranteed":
            continue
        sz = int(row.get("size") or 0)
        if is_bench_large(sz):
            out.append(sz)
    return out


def wait_local_bytes_clear(
    dest: Path,
    entry: FileEntry,
    *,
    timeout_s: float,
    on_tick: Callable[[dict[str, Any]], None] | None,
    timeline: dict[str, Any] | None = None,
    t0: float | None = None,
) -> tuple[bool, str]:
    """Evict/drain local bytes after isUploaded — нужен перед следующим ≥100MB в BACKUP."""
    if not dest.exists():
        return True, ""
    if not has_local_bytes(dest):
        return True, ""
    if not upload_settled(dest):
        return False, "локаль остаётся, файл ещё не settled в облаке"
    pending: dict[Path, FileEntry] = {dest: entry}
    last_evict: dict[Path, float] = {}
    deadline = time.monotonic() + timeout_s
    link_note = ""
    while time.monotonic() < deadline:
        if stop_check():
            return False, "остановлено"
        snap = icloud_link_snapshot()
        if snap.get("ok") is False:
            link_note = str(snap.get("detail") or "iCloud недоступен")
        else:
            link_note = str(snap.get("detail") or "")
        if not has_local_bytes(dest) or (is_dataless(dest) and not has_local_bytes(dest)):
            return True, link_note
        obs = observe_file(dest)
        if timeline is not None and t0 is not None:
            timeline["live"]["current_segment"] = "after_cloud"
            finalize_timeline(timeline, t0=t0, done=False)
        if on_tick:
            on_tick({"stage": "evicting", "obs": obs, "link": link_note})
        try:
            poll_upload_window(
                pending,
                last_evict,
                pause_check=pause_check,
                check_link=False,
            )
        except Exception:
            pass
        time.sleep(2.0)
    return False, link_note or "таймаут evict локали"


def ensure_prior_large_locals_clear(
    backup_root: Path,
    fixtures_dir: Path,
    prior_sizes: list[int],
    *,
    timeout_s: float,
    on_tick: Callable[[dict[str, Any]], None] | None,
) -> tuple[bool, str]:
    for sz in prior_sizes:
        entry = entry_for_bench_size(sz, fixtures_dir)
        dest = dest_for(entry, backup_root)
        ok, err = wait_local_bytes_clear(
            dest,
            entry,
            timeout_s=timeout_s,
            on_tick=on_tick,
        )
        if not ok:
            name = dest.name
            return False, f"{name}: {err}"
    return True, ""


def wait_guaranteed(
    dest: Path,
    entry: FileEntry,
    *,
    timeout_s: float,
    on_tick: Callable[[dict[str, Any]], None] | None,
    t0: float,
    timeline: dict[str, Any],
    wait_evict: bool = False,
    after_cloud_timeout_s: float = DEFAULT_BENCH_AFTER_CLOUD_SEC,
) -> tuple[bool, str]:
    pending: dict[Path, FileEntry] = {dest: entry}
    last_evict: dict[Path, float] = {}
    deadline = time.monotonic() + timeout_s
    link_note = ""
    live = timeline["live"]
    cloud_mono: float | None = None

    def mark_guaranteed() -> None:
        if timeline.get("guaranteed_at_s") is None:
            timeline["guaranteed_at_s"] = _round_s(time.monotonic() - t0)
        finalize_timeline(timeline, t0=t0, done=True)

    def mark_cloud() -> None:
        if timeline.get("cloud_at_s") is None:
            timeline["cloud_at_s"] = _round_s(time.monotonic() - t0)

    while pending and time.monotonic() < deadline:
        if stop_check():
            return False, "остановлено"
        snap = icloud_link_snapshot()
        if snap.get("ok") is False:
            link_note = str(snap.get("detail") or "iCloud недоступен")
        else:
            link_note = str(snap.get("detail") or "")
        obs = observe_file(dest)
        if obs.get("uploaded"):
            mark_cloud()
            if cloud_mono is None:
                cloud_mono = time.monotonic()
        stage = "waiting_upload"
        if obs["local_bytes"] and obs["logical_bytes"]:
            stage = "uploading" if obs.get("uploading") or obs.get("isz") else "local"
        if timeline.get("cloud_at_s") is not None:
            live["current_segment"] = "after_cloud"
        else:
            live["current_segment"] = "upload"
        finalize_timeline(timeline, t0=t0, done=False)
        if obs.get("uploaded") and not obs["local_bytes"] and obs["dataless"]:
            mark_guaranteed()
            return True, ""
        if not wait_evict and obs.get("uploaded") and upload_settled(dest):
            try:
                poll_upload_window(
                    pending,
                    last_evict,
                    pause_check=pause_check,
                    check_link=False,
                )
            except Exception:
                pass
            mark_guaranteed()
            note = link_note
            if obs["local_bytes"]:
                note = (note + "; " if note else "") + "в облаке, локаль не evict"
            return True, note
        if (
            not wait_evict
            and cloud_mono is not None
            and time.monotonic() - cloud_mono >= after_cloud_timeout_s
            and obs.get("uploaded")
        ):
            mark_guaranteed()
            return True, link_note or "в облаке (таймаут after_cloud)"
        if upload_settled(dest) and is_dataless(dest):
            mark_cloud()
            mark_guaranteed()
            pending.clear()
            break
        if on_tick:
            on_tick({"stage": stage, "obs": obs, "link": link_note})
        try:
            poll_upload_window(
                pending,
                last_evict,
                pause_check=pause_check,
                check_link=False,
            )
        except Exception:
            pass
        if not pending:
            mark_cloud()
            mark_guaranteed()
            return True, ""
        time.sleep(2.0)

    if upload_settled(dest) and (is_dataless(dest) or not has_local_bytes(dest)):
        mark_cloud()
        mark_guaranteed()
        return True, ""
    finalize_timeline(timeline, t0=t0, done=False)
    return False, link_note or "таймаут заливки"


def run_bench(args: argparse.Namespace) -> int:
    global _STOP
    bench_dir = args.bench_dir.resolve()
    fixtures_dir = args.fixtures_dir.resolve()
    backup_root = args.backup_root.resolve()
    state_dir = args.state_dir.resolve()
    status_path = bench_dir / "status.json"
    results_path = bench_dir / "results.jsonl"
    log_path = bench_dir / "bench.log"
    bench_dir.mkdir(parents=True, exist_ok=True)

    def log(msg: str) -> None:
        line = f"{utc_now()} {msg}"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(line, file=sys.stderr)

    max_bytes, max_source = resolve_max_bytes(args, fixtures_dir, log=log)
    if max_bytes <= 0:
        print("Нужен положительный --max-bytes или фикстуры в кэше", file=sys.stderr)
        return 1
    log(f"фикстуры и копирование: {fixtures_dir} → iCloud (без Kingston)")

    sizes = bench_size_ladder(max_bytes)
    if args.limit_sizes and args.limit_sizes > 0:
        sizes = sizes[: args.limit_sizes]

    run_id = str(uuid.uuid4())[:8]
    run_start = time.monotonic()
    files_state: list[dict[str, Any]] = [
        {
            "size": s,
            "name": rel_for_size(s).split("/")[-1],
            "stage": "pending",
            "error": "",
            "logical_bytes": 0,
            "local_bytes": 0,
            "dataless": False,
            "isz": 0,
            "uploaded": None,
            "uploading": None,
            "timeline": new_timeline(),
        }
        for s in sizes
    ]

    payload: dict[str, Any] = {
        "phase": "idle",
        "run_id": run_id,
        "updated_at": utc_now(),
        "sizes_total": len(sizes),
        "index": 0,
        "current_size": None,
        "max_bytes_source": max_source,
        "max_bytes_flash": max_bytes,
        "backup_root": str(backup_root),
        "icloud_folder": f"{BENCH_VOLUME}/{BENCH_SUB}",
        "summary": {
            "last_guaranteed_size": None,
            "largest_failed_size": None,
            "failed_count": 0,
            "elapsed_mono_s": 0.0,
        },
        "files": files_state,
        "link": "",
    }

    if args.dry_run:
        payload["phase"] = "dry_run"
        for i, s in enumerate(sizes):
            files_state[i]["stage"] = "planned"
        write_status(status_path, payload)
        log(f"dry-run: {len(sizes)} размеров до {format_bytes(max_bytes)}")
        return 0

    if args.prepare_fixtures:
        payload["phase"] = "preparing_fixtures"
        write_status(status_path, payload)
        for i, size in enumerate(sizes):
            if stop_check():
                break
            fp = fixture_path(fixtures_dir, size)
            file_row = files_state[i]
            file_row["stage"] = "generating"
            payload["index"] = i
            payload["current_size"] = size
            payload["updated_at"] = utc_now()
            write_status(status_path, payload)
            digest = generate_fixture(fp, size, log=log)
            file_row["stage"] = "fixture_ready"
            file_row["logical_bytes"] = size
            file_row["local_bytes"] = size
            file_row["fixture_sha256"] = digest
        payload["phase"] = "fixtures_ready"
        payload["current_size"] = None
        payload["updated_at"] = utc_now()
        write_status(status_path, payload)
        log(f"фикстуры в кэше: {len(sizes)} файлов до {format_bytes(max_bytes)}")
        return 0

    if args.open:
        try:
            from icloud_bench_web import ensure_server  # noqa: PLC0415

            ensure_server(bench_dir, args.web_port, open_browser=True)
        except Exception as exc:
            log(f"веб: {exc}")

    worker = ensure_upload_worker(state_dir, backup_root=backup_root)
    log(f"upload_worker: {worker}")

    payload["phase"] = "running"
    write_status(status_path, payload)

    last_flush = 0.0

    def flush(force: bool = False) -> None:
        nonlocal last_flush
        now = time.time()
        if not force and now - last_flush < STATUS_FLUSH_SEC:
            return
        last_flush = now
        payload["updated_at"] = utc_now()
        payload["summary"]["elapsed_mono_s"] = round(time.monotonic() - run_start, 2)
        write_status(status_path, payload)

    for idx, size in enumerate(sizes):
        if stop_check():
            break
        file_row = files_state[idx]
        payload["index"] = idx
        payload["current_size"] = size
        rel = rel_for_size(size)
        entry = FileEntry(
            volume=BENCH_VOLUME,
            rel=rel,
            src=fixture_path(fixtures_dir, size),
            size=size,
        )
        dest = dest_for(entry, backup_root)
        timeline = new_timeline()
        file_row["timeline"] = timeline
        t_file_start = time.monotonic()

        file_row["stage"] = "generating"
        flush(force=True)

        try:
            digest = generate_fixture(entry.src, size, log=log)
        except OSError as exc:
            file_row["stage"] = "failed"
            file_row["error"] = str(exc)
            payload["summary"]["failed_count"] += 1
            if payload["summary"]["largest_failed_size"] is None:
                payload["summary"]["largest_failed_size"] = size
            else:
                payload["summary"]["largest_failed_size"] = max(
                    int(payload["summary"]["largest_failed_size"]), size
                )
            append_result(
                results_path,
                {"run_id": run_id, "size": size, "stage": "failed", "error": str(exc)},
            )
            flush(force=True)
            continue

        timeline["prep_s"] = _round_s(time.monotonic() - t_file_start)
        serialize_large = not bool(args.no_serialize_large)
        prior_larges = prior_guaranteed_large_sizes(files_state, idx)

        def on_link_tick(extra: dict[str, Any]) -> None:
            payload["link"] = extra.get("link", "")
            if extra.get("stage"):
                file_row["stage"] = str(extra["stage"])
            if extra.get("obs"):
                file_row.update(extra["obs"])
            flush()

        if serialize_large and (is_bench_large(size) or prior_larges):
            file_row["stage"] = "evicting_prior"
            flush(force=True)
            ok_pre, err_pre = ensure_prior_large_locals_clear(
                backup_root,
                fixtures_dir,
                prior_larges,
                timeout_s=float(args.evict_timeout),
                on_tick=on_link_tick,
            )
            if not ok_pre:
                file_row["stage"] = "failed"
                file_row["error"] = err_pre
                payload["summary"]["failed_count"] += 1
                payload["summary"]["largest_failed_size"] = max(
                    int(payload["summary"]["largest_failed_size"] or 0),
                    size,
                )
                append_result(
                    results_path,
                    {
                        "run_id": run_id,
                        "size": size,
                        "stage": "failed",
                        "error": err_pre,
                        "timeline": timeline,
                    },
                )
                flush(force=True)
                continue

        file_row["stage"] = "copying"
        timeline["live"]["current_segment"] = "copy"
        flush(force=True)
        t0 = time.monotonic()

        def on_copy_chunk(written: int) -> None:
            timeline["live"]["copy_progress_bytes"] = written
            finalize_timeline(timeline, t0=t0, done=False)
            flush()

        try:
            copy_and_verify(
                entry,
                dest,
                pause_check=pause_check,
                stop_check=stop_check,
                on_chunk=on_copy_chunk,
            )
        except Exception as exc:
            file_row["stage"] = "failed"
            file_row["error"] = str(exc)
            payload["summary"]["failed_count"] += 1
            payload["summary"]["largest_failed_size"] = max(
                int(payload["summary"]["largest_failed_size"] or 0),
                size,
            )
            append_result(
                results_path,
                {"run_id": run_id, "size": size, "stage": "failed", "error": str(exc)},
            )
            flush(force=True)
            continue

        timeline["copy_end_s"] = _round_s(time.monotonic() - t0)
        timeline["live"]["copy_progress_bytes"] = size
        finalize_timeline(timeline, t0=t0, done=False)
        file_row["stage"] = "local"
        obs = observe_file(dest)
        file_row.update(obs)

        def on_wait_tick(extra: dict[str, Any]) -> None:
            file_row["stage"] = extra.get("stage", "waiting_upload")
            file_row.update(extra.get("obs") or {})
            payload["link"] = extra.get("link", "")
            flush()

        ok, err = wait_guaranteed(
            dest,
            entry,
            timeout_s=float(args.per_file_timeout),
            on_tick=on_wait_tick,
            t0=t0,
            timeline=timeline,
            wait_evict=bool(args.wait_evict),
            after_cloud_timeout_s=float(args.after_cloud_timeout),
        )
        if ok and serialize_large and is_bench_large(size):
            ok_ev, err_ev = wait_local_bytes_clear(
                dest,
                entry,
                timeout_s=float(args.evict_timeout),
                on_tick=on_wait_tick,
                timeline=timeline,
                t0=t0,
            )
            if not ok_ev:
                ok = False
                err = err_ev
            else:
                timeline["guaranteed_at_s"] = _round_s(time.monotonic() - t0)
                finalize_timeline(timeline, t0=t0, done=True)
        if not ok:
            finalize_timeline(timeline, t0=t0, done=False)
        file_row.update(observe_file(dest))

        if ok:
            file_row["stage"] = "guaranteed"
            payload["summary"]["last_guaranteed_size"] = size
            append_result(
                results_path,
                {
                    "run_id": run_id,
                    "size": size,
                    "stage": "guaranteed",
                    "sha256": digest,
                    "timeline": timeline,
                },
            )
            if not args.keep_fixtures and entry.src.is_file():
                try:
                    entry.src.unlink()
                except OSError:
                    pass
        else:
            file_row["stage"] = "timeout" if "таймаут" in err else "failed"
            file_row["error"] = err
            payload["summary"]["failed_count"] += 1
            payload["summary"]["largest_failed_size"] = max(
                int(payload["summary"]["largest_failed_size"] or 0),
                size,
            )
            append_result(
                results_path,
                {
                    "run_id": run_id,
                    "size": size,
                    "stage": file_row["stage"],
                    "error": err,
                    "timeline": timeline,
                },
            )
            if dest.exists():
                try:
                    partial_for(dest).unlink(missing_ok=True)
                except OSError:
                    pass

        flush(force=True)

    payload["phase"] = "done"
    payload["current_size"] = None
    flush(force=True)
    log("bench завершён")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bench-dir", type=Path, default=DEFAULT_BENCH_DIR)
    ap.add_argument("--fixtures-dir", type=Path, default=FIXTURES_DIR)
    ap.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--max-bytes", type=int, default=None)
    ap.add_argument(
        "--max-from-inventory",
        action="store_true",
        help="взять max из Output/iCloudOffload/inventory.jsonl (после offload с SSD)",
    )
    ap.add_argument(
        "--max-from-manifest",
        action="store_true",
        help="взять max из manifest.jsonl",
    )
    ap.add_argument(
        "--scan-kingston",
        action="store_true",
        help="скан K-DATA для max (медленно; обычно не нужен)",
    )
    ap.add_argument("--limit-sizes", type=int, default=0, help="только первые N размеров")
    ap.add_argument(
        "--per-file-timeout",
        type=int,
        default=DEFAULT_PER_FILE_TIMEOUT_S,
        help="секунд монотонного ожидания заливки на файл",
    )
    ap.add_argument(
        "--wait-evict",
        action="store_true",
        help="как offload: ждать dataless/evict внутри wait_guaranteed (может висеть на brctl -2008)",
    )
    ap.add_argument(
        "--evict-timeout",
        type=float,
        default=DEFAULT_BENCH_EVICT_TIMEOUT_S,
        help="секунд ждать снятие локали ≥100MB между ступенями (см. ICLOUD_BENCH_EVICT_TIMEOUT_SEC)",
    )
    ap.add_argument(
        "--no-serialize-large",
        action="store_true",
        help="не ждать evict между ступенями ≥100MB (старое поведение, риск stall bird)",
    )
    ap.add_argument(
        "--after-cloud-timeout",
        type=float,
        default=DEFAULT_BENCH_AFTER_CLOUD_SEC,
        help="при --wait-evict: секунд после облака до мягкого завершения",
    )
    ap.add_argument("--keep-fixtures", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--prepare-fixtures",
        action="store_true",
        help="сгенерировать всю лестницу bench_*.bin в кэше (без копирования в iCloud)",
    )
    ap.add_argument("--open", action="store_true", help="открыть дашборд :8793")
    ap.add_argument("--web-port", type=int, default=8793)
    args = ap.parse_args()
    return run_bench(args)


if __name__ == "__main__":
    raise SystemExit(main())