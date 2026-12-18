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
    copy_and_verify,
    dest_for,
    has_local_bytes,
    icloud_item_upload_info,
    icloud_link_snapshot,
    is_dataless,
    partial_for,
    poll_upload_window,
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
    if n < MB100:
        return f"{n / 1024:.1f} KiB"
    return f"{n / (1024**3):.2f} GiB" if n >= 1024**3 else f"{n / MB100:.0f} MiB"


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


def max_bytes_kingston() -> int | None:
    summary = scan_volumes(KINGSTON_VOLUMES)
    if not summary.files:
        return None
    return max(e.size for e in summary.files)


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


def wait_guaranteed(
    dest: Path,
    entry: FileEntry,
    *,
    timeout_s: float,
    on_tick: Callable[[dict[str, Any]], None] | None,
    t0: float,
    timeline: dict[str, Any],
) -> tuple[bool, str]:
    pending: dict[Path, FileEntry] = {dest: entry}
    last_evict: dict[Path, float] = {}
    deadline = time.monotonic() + timeout_s
    link_note = ""
    live = timeline["live"]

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

    max_bytes = args.max_bytes
    if max_bytes is None:
        if args.max_from_manifest:
            max_bytes = max_bytes_manifest(state_dir / "manifest.jsonl")
            if max_bytes:
                log(f"max из manifest: {format_bytes(max_bytes)}")
        if not max_bytes:
            scanned = max_bytes_kingston()
            if scanned:
                max_bytes = scanned
                log(f"max на Kingston: {format_bytes(max_bytes)}")
    if max_bytes is None:
        print("Укажите --max-bytes или подключите K-DATA / --max-from-manifest", file=sys.stderr)
        return 1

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
        )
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
        "--max-from-manifest",
        action="store_true",
        help="если нет Kingston — max size из Output/iCloudOffload/manifest.jsonl",
    )
    ap.add_argument("--limit-sizes", type=int, default=0, help="только первые N размеров")
    ap.add_argument(
        "--per-file-timeout",
        type=int,
        default=DEFAULT_PER_FILE_TIMEOUT_S,
        help="секунд монотонного ожидания заливки на файл",
    )
    ap.add_argument("--keep-fixtures", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--open", action="store_true", help="открыть дашборд :8793")
    ap.add_argument("--web-port", type=int, default=8793)
    args = ap.parse_args()
    return run_bench(args)


if __name__ == "__main__":
    raise SystemExit(main())