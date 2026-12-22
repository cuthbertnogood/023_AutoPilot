#!/usr/bin/env python3
"""Bench2: one-shot vs tiered ffmpeg concat (-c copy) on staged Normal run."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DEFAULT = ROOT / "Output" / "Bench2"
sys.path.insert(0, str(ROOT / "scripts"))

from autopilot_paths import sd_card_mount  # noqa: E402
from bench2_work import (  # noqa: E402
    OUTPUT_BENCH2_DIR,
    RUN_PID,
    Bench2Dirs,
    bench2_paused,
    clear_bench2_control,
    prepare_bench2_layout,
    publish_bench2_chunk,
    publish_bench2_output,
    resolve_bench2_dirs,
    save_launch_config,
)
from bench_host_stats import HostMonitor, iostat_disk_for_path, resolve_monitor_disk  # noqa: E402
from bench_mp4_merge_vs_ffmpeg import (  # noqa: E402
    persist_host_load,
    probe_duration,
    publish_host_series,
    run_ffmpeg,
    stage_clips,
    write_status,
)
from bench_work import ActiveTimer, ChildPause, prepare_bench_media_volume  # noqa: E402
from concat_normal_run import Clip, contiguous_runs, list_clips  # noqa: E402

def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _out_size(path: Path) -> int:
    partial = path.with_name(path.name + ".partial")
    for p in (path, partial):
        if p.is_file():
            return p.stat().st_size
    return 0


def start_progress_watcher(
    web_dir: Path,
    status: dict[str, Any],
    out: Path,
    bytes_total: int,
    *,
    status_key: str,
) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def _loop() -> None:
        while not stop.is_set():
            ob = _out_size(out)
            pct = min(99.0, (ob / max(bytes_total, 1)) * 100.0) if ob else 0.0
            block = dict(status.get(status_key) or {})
            block.update({"state": "running", "out_bytes": ob, "pct": pct})
            status[status_key] = block
            write_status(web_dir, status)
            stop.wait(1.0)

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return stop, thread


def merge_with_progress(
    sources: list[Path],
    out: Path,
    bytes_total: int,
    timer: ActiveTimer,
    child_pause: ChildPause,
    wait_pause: Callable[[], None],
) -> tuple[float, dict[str, Any]]:
    _sec, _cmd, prog = run_ffmpeg(
        sources,
        out,
        bytes_total,
        active_timer=timer,
        child_pause=child_pause,
        wait_pause=wait_pause,
    )
    mb_s = (prog.out_bytes / _sec / 1e6) if _sec > 0 else 0.0
    return _sec, {
        "seconds": round(_sec, 3),
        "MB_s": round(mb_s, 2),
        "out_bytes": prog.out_bytes,
        "cmd": _cmd,
    }


def batched(items: list[Path], size: int) -> list[list[Path]]:
    n = max(1, size)
    return [items[i : i + n] for i in range(0, len(items), n)]


def resolve_staged_names(stage_dir: Path, clips: list[Clip]) -> list[Path]:
    return [stage_dir / c.path.name for c in clips]


def wait_if_paused(web_dir: Path) -> None:
    while bench2_paused(web_dir):
        time.sleep(0.2)


def begin_host_phase(web_dir: Path, watch: Path) -> HostMonitor:
    disk = resolve_monitor_disk(iostat_disk_for_path(watch))
    mon = HostMonitor(
        watch_path=watch,
        disk=disk,
        interval=1.0,
        paused_check=lambda: bench2_paused(web_dir),
    )
    mon.start()
    return mon


def end_host_phase(
    mon: HostMonitor | None,
    name: str,
    host_stats: dict[str, Any],
    bench_dir: Path,
    web_dir: Path,
    stamp: str,
) -> None:
    if mon is None:
        return
    host_stats[name] = mon.stop()
    publish_host_series(bench_dir, web_dir, stamp, host_stats)


def run_one_shot(
    *,
    staged: list[Path],
    bytes_total: int,
    dirs: Bench2Dirs,
    write_out: str,
    keep_outputs: bool,
    status: dict[str, Any],
    web_dir: Path,
    bench_dir: Path,
    stamp: str,
    host_stats: dict[str, Any],
    timer_total: ActiveTimer,
    child_pause: ChildPause,
    run_label: str,
) -> dict[str, Any]:
    internal_out = dirs.merge_dir / f"{run_label}.mp4"
    external_out = dirs.publish_dir / f"{run_label}.mp4"
    out = external_out if write_out == "external" else internal_out
    status.update(
        {
            "phase": "final_merge",
            "final": {"state": "running", "pct": 0.0, "out_bytes": 0},
            "activity": "one-shot ffmpeg concat",
        }
    )
    write_status(web_dir, status)
    mon = begin_host_phase(web_dir, dirs.merge_dir)
    t_merge = ActiveTimer()
    watch_stop, watch_thr = start_progress_watcher(
        web_dir, status, out, bytes_total, status_key="final"
    )
    try:
        sec, merge_info = merge_with_progress(
            staged,
            out,
            bytes_total,
            t_merge,
            child_pause,
            lambda: wait_if_paused(web_dir),
        )
    finally:
        watch_stop.set()
        watch_thr.join(timeout=2)
    end_host_phase(mon, "final_merge", host_stats, bench_dir, web_dir, stamp)
    merge_info["path"] = str(out)
    merge_info["duration_sec"] = probe_duration(out)
    status["final"] = {**merge_info, "state": "done", "pct": 100.0}

    publish_info: dict[str, Any] = {"state": "done", "skipped": True}
    if keep_outputs and write_out == "internal" and out != external_out:
        status["phase"] = "publish"
        status["publish"] = {"state": "running", "pct": 0.0}
        write_status(web_dir, status)
        pub_mon = begin_host_phase(web_dir, dirs.publish_dir)
        t_pub = ActiveTimer()
        import shutil

        publish_dir = dirs.publish_dir
        publish_dir.mkdir(parents=True, exist_ok=True)
        dest = publish_dir / out.name
        if dest.exists():
            dest.unlink()
        src_size = out.stat().st_size
        watch_stop, watch_thr = start_progress_watcher(
            web_dir, status, dest, src_size, status_key="publish"
        )

        shutil.copy2(out, dest)
        watch_stop.set()
        watch_thr.join(timeout=2)
        got = dest.stat().st_size
        want = out.stat().st_size
        if got != want:
            raise RuntimeError(f"publish size mismatch: {got} != {want}")
        out.unlink(missing_ok=True)
        final = dest
        end_host_phase(pub_mon, "publish", host_stats, bench_dir, web_dir, stamp)
        publish_info = {
            "state": "done",
            "seconds": round(t_pub.elapsed(), 3),
            "path": str(final),
        }
        merge_info["archive_path"] = str(final)
    elif write_out == "external":
        merge_info["archive_path"] = str(out)

    status["final"] = {**merge_info, "state": "done", "pct": 100.0}
    status["publish"] = publish_info
    return {
        "strategy": "one-shot",
        "write_out": write_out,
        "merge": merge_info,
        "publish": publish_info,
        "wall_s": round(timer_total.elapsed(), 3),
        "final_merge_s": merge_info["seconds"],
    }


def run_tiered(
    *,
    staged: list[Path],
    clips: list[Clip],
    bytes_total: int,
    batch_size: int,
    dirs: Bench2Dirs,
    final_read: str,
    delete_staged_batches: bool,
    keep_outputs: bool,
    status: dict[str, Any],
    web_dir: Path,
    bench_dir: Path,
    stamp: str,
    host_stats: dict[str, Any],
    timer_total: ActiveTimer,
    child_pause: ChildPause,
    run_label: str,
) -> dict[str, Any]:
    batches = batched(staged, batch_size)
    chunk_paths: list[Path] = []
    phase_times: dict[str, float] = {"mini_merge_s": 0.0, "chunk_publish_s": 0.0, "final_merge_s": 0.0, "publish_s": 0.0}
    status["batch"] = {"total": len(batches), "index": 0}
    write_status(web_dir, status)

    for bi, batch in enumerate(batches, start=1):
        wait_if_paused(web_dir)
        chunk_name = f"{run_label}_chunk{bi:02d}of{len(batches):02d}.mp4"
        chunk_scratch = dirs.merge_dir / chunk_name
        batch_bytes = sum(p.stat().st_size for p in batch if p.is_file())
        status.update(
            {
                "phase": "mini_merge",
                "batch": {
                    "index": bi,
                    "total": len(batches),
                    "clips_in_batch": len(batch),
                    "chunk_name": chunk_name,
                },
                "activity": f"mini-merge {bi}/{len(batches)}",
            }
        )
        write_status(web_dir, status)
        mini_mon = begin_host_phase(web_dir, dirs.merge_dir)
        t0 = ActiveTimer()
        sec, _info = merge_with_progress(
            batch,
            chunk_scratch,
            batch_bytes,
            t0,
            child_pause,
            lambda: wait_if_paused(web_dir),
        )
        end_host_phase(mini_mon, f"mini_merge_{bi:02d}", host_stats, bench_dir, web_dir, stamp)
        phase_times["mini_merge_s"] += sec

        status["phase"] = "chunk_publish"
        status["chunk_publish"] = {
            "state": "running",
            "pct": 0.0,
            "name": chunk_name,
            "index": bi,
            "total": len(batches),
        }
        write_status(web_dir, status)
        ch_mon = begin_host_phase(web_dir, dirs.chunks_dir)
        t_pub = ActiveTimer()
        dest_chunk = dirs.chunks_dir / chunk_name
        pub_stop, pub_thr = start_progress_watcher(
            web_dir,
            status,
            dest_chunk,
            chunk_scratch.stat().st_size,
            status_key="chunk_publish",
        )
        try:
            published = publish_bench2_chunk(chunk_scratch, dirs.chunks_dir)
        finally:
            pub_stop.set()
            pub_thr.join(timeout=2)
        end_host_phase(ch_mon, f"chunk_publish_{bi:02d}", host_stats, bench_dir, web_dir, stamp)
        phase_times["chunk_publish_s"] += t_pub.elapsed()
        chunk_paths.append(published)

        if delete_staged_batches:
            for p in batch:
                p.unlink(missing_ok=True)

    if final_read == "internal":
        final_sources: list[Path] = []
        for cp in chunk_paths:
            dest = dirs.merge_dir / cp.name
            if dest.resolve() != cp.resolve():
                shutil_copy(cp, dest)
            final_sources.append(dest)
    else:
        final_sources = chunk_paths

    final_internal = dirs.merge_dir / f"{run_label}_tiered.mp4"
    status.update(
        {
            "phase": "final_merge",
            "activity": "final concat from chunks",
            "final": {"state": "running"},
        }
    )
    write_status(web_dir, status)
    fin_mon = begin_host_phase(web_dir, dirs.merge_dir)
    t_fin = ActiveTimer()
    fin_bytes = sum(p.stat().st_size for p in final_sources)
    watch_stop, watch_thr = start_progress_watcher(
        web_dir, status, final_internal, fin_bytes, status_key="final"
    )
    try:
        fin_sec, fin_info = merge_with_progress(
            final_sources,
            final_internal,
            fin_bytes,
            t_fin,
            child_pause,
            lambda: wait_if_paused(web_dir),
        )
    finally:
        watch_stop.set()
        watch_thr.join(timeout=2)
    end_host_phase(fin_mon, "final_merge", host_stats, bench_dir, web_dir, stamp)
    phase_times["final_merge_s"] = fin_sec
    fin_info["path"] = str(final_internal)
    fin_info["duration_sec"] = probe_duration(final_internal)

    publish_info: dict[str, Any] = {"state": "done", "skipped": True}
    if keep_outputs:
        import shutil

        status["phase"] = "publish"
        status["publish"] = {"state": "running", "pct": 0.0}
        write_status(web_dir, status)
        pub_mon = begin_host_phase(web_dir, dirs.publish_dir)
        t_p = ActiveTimer()
        publish_dir = dirs.publish_dir
        publish_dir.mkdir(parents=True, exist_ok=True)
        dest = publish_dir / final_internal.name
        if dest.exists():
            dest.unlink()
        src_size = final_internal.stat().st_size
        w_stop, w_thr = start_progress_watcher(
            web_dir, status, dest, src_size, status_key="publish"
        )
        shutil.copy2(final_internal, dest)
        w_stop.set()
        w_thr.join(timeout=2)
        if dest.stat().st_size != src_size:
            raise RuntimeError("tiered publish size mismatch")
        final_internal.unlink(missing_ok=True)
        archived = dest
        end_host_phase(pub_mon, "publish", host_stats, bench_dir, web_dir, stamp)
        phase_times["publish_s"] = t_p.elapsed()
        publish_info = {
            "state": "done",
            "seconds": round(t_p.elapsed(), 3),
            "path": str(archived),
        }
        fin_info["archive_path"] = str(archived)

    status["final"] = {**fin_info, "state": "done", "pct": 100.0}
    status["publish"] = publish_info
    if not keep_outputs:
        final_internal.unlink(missing_ok=True)
        for cp in chunk_paths:
            cp.unlink(missing_ok=True)
    wall_s = round(sum(phase_times.values()), 3)
    return {
        "strategy": "tiered",
        "batch_size": batch_size,
        "final_read": final_read,
        "chunks": len(chunk_paths),
        "merge": fin_info,
        "publish": publish_info,
        "phases_s": {k: round(v, 3) for k, v in phase_times.items()},
        "wall_s": wall_s,
    }


def shutil_copy(src: Path, dest: Path) -> None:
    import shutil

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    shutil.copy2(src, dest)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bench-dir", type=Path, default=OUTPUT_BENCH2_DIR)
    ap.add_argument("--web-dir", type=Path, default=OUTPUT_BENCH2_DIR)
    ap.add_argument("--mount", default=None)
    ap.add_argument("--camera", choices=("Front", "Back"), default="Front")
    ap.add_argument("--run", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument(
        "--strategy",
        choices=("one-shot", "tiered", "matrix"),
        default="one-shot",
    )
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--batch-sizes", default="5,10,20,50")
    ap.add_argument("--final-read", choices=("internal", "external"), default="external")
    ap.add_argument("--write-out", choices=("internal", "external"), default="internal")
    ap.add_argument("--skip-stage", action="store_true")
    ap.add_argument("--share-stage-with-bench1", action="store_true")
    ap.add_argument("--no-delete-staged", action="store_true")
    ap.add_argument("--keep-outputs", action="store_true", default=True)
    ap.add_argument("--no-keep-outputs", action="store_false", dest="keep_outputs")
    ap.add_argument("--stage-dir", type=Path, default=None)
    ap.add_argument("--merge-dir", type=Path, default=None)
    ap.add_argument("--chunks-dir", type=Path, default=None)
    ap.add_argument("--publish-dir", type=Path, default=None)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--web-port", type=int, default=8792)
    args = ap.parse_args()

    web_dir = args.web_dir.resolve()
    bench_dir = args.bench_dir.resolve()
    web_dir.mkdir(parents=True, exist_ok=True)
    bench_dir.mkdir(parents=True, exist_ok=True)

    dirs = resolve_bench2_dirs(
        stage_dir=args.stage_dir,
        merge_dir=args.merge_dir,
        chunks_dir=args.chunks_dir,
        publish_dir=args.publish_dir,
    )
    prepare_bench_media_volume()
    prepare_bench2_layout(dirs)

    mount = args.mount or sd_card_mount()
    folder = Path(mount) / "Normal" / args.camera
    if not folder.is_dir():
        print(f"missing {folder}", file=sys.stderr)
        return 1

    all_clips = list_clips(folder)
    runs = contiguous_runs(all_clips)
    if not runs:
        print("no clips", file=sys.stderr)
        return 1
    idx = args.run if 0 <= args.run < len(runs) else max(range(len(runs)), key=lambda i: len(runs[i]))
    run_clips = runs[idx]
    if args.limit > 0:
        run_clips = run_clips[: args.limit]

    bytes_total = sum(c.path.stat().st_size for c in run_clips)
    stamp = _now_stamp()
    session_stamp = stamp
    timer_total = ActiveTimer()
    child_pause = ChildPause()
    host_stats: dict[str, Any] = {}
    launch = {
        "mount": mount,
        "camera": args.camera,
        "run": idx,
        "limit": args.limit,
        "strategy": args.strategy,
        "batch_size": args.batch_size,
        "final_read": args.final_read,
        "write_out": args.write_out,
        "skip_stage": args.skip_stage,
        "share_stage_with_bench1": args.share_stage_with_bench1,
        "delete_staged_batches": not args.no_delete_staged,
        "bench_dir": str(bench_dir),
        "stage_dir": str(dirs.stage_dir),
        "merge_dir": str(dirs.merge_dir),
        "chunks_dir": str(dirs.chunks_dir),
        "publish_dir": str(dirs.publish_dir),
    }
    save_launch_config(web_dir, launch)

    pid_path = web_dir / RUN_PID
    pid_path.write_text(str(os.getpid()) + "\n", encoding="utf-8")

    status: dict[str, Any] = {
        "phase": "idle",
        "bench": "bench2",
        "strategy": args.strategy,
        "batch_size": args.batch_size,
        "final_read": args.final_read,
        "write_out": args.write_out,
        "sd_mount": mount,
        "camera": args.camera,
        "run": idx,
        "stage_dir": str(dirs.stage_dir),
        "merge_dir": str(dirs.merge_dir),
        "chunks_dir": str(dirs.chunks_dir),
        "publish_dir": str(dirs.publish_dir),
        "out_dir": str(dirs.publish_dir),
        "input": {
            "clips": len(run_clips),
            "bytes": bytes_total,
        },
        "bytes_total": bytes_total,
    }

    if args.open:
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "bench2_web.py"),
                "--web-dir",
                str(web_dir),
                "--port",
                str(args.web_port),
                "--ensure",
                "--open",
            ],
            check=False,
        )

    staged: list[Path] = []
    stage_info: dict[str, Any] = {"skipped": args.skip_stage}
    try:
        if not args.skip_stage:
            status["phase"] = "staging"
            write_status(web_dir, status)
            stage_mon = begin_host_phase(web_dir, dirs.stage_dir)

            def on_prog(i: int, n: int, _total: int, _el: float, name: str, **kw: Any) -> None:
                status["stage"] = {"i": i, "n": n, "current_name": name, **kw}
                status["activity"] = f"stage {i}/{n}"
                write_status(web_dir, status)

            staged, stage_sec, _, extra = stage_clips(
                run_clips,
                dirs.stage_dir,
                force=False,
                on_progress=on_prog,
                wait_pause=lambda: wait_if_paused(web_dir),
                elapsed=timer_total.elapsed,
            )
            end_host_phase(stage_mon, "stage", host_stats, bench_dir, web_dir, session_stamp)
            stage_info = {"seconds": stage_sec, **extra, "skipped": False}
        else:
            staged = [p for p in resolve_staged_names(dirs.stage_dir, run_clips) if p.is_file()]
            missing = len(run_clips) - len(staged)
            if missing:
                print(f"skip-stage but missing {missing} files in {dirs.stage_dir}", file=sys.stderr)
                return 1
            stage_info["reused"] = len(staged)

        status["stage"] = stage_info
        write_status(web_dir, status)

        results_runs: list[dict[str, Any]] = []
        run_label = f"bench2_run{idx}_{len(run_clips)}"

        def run_strategy(strat: str, batch_size: int) -> dict[str, Any]:
            if strat == "one-shot":
                return run_one_shot(
                    staged=staged,
                    bytes_total=bytes_total,
                    dirs=dirs,
                    write_out=args.write_out,
                    keep_outputs=args.keep_outputs,
                    status=status,
                    web_dir=web_dir,
                    bench_dir=bench_dir,
                    stamp=session_stamp,
                    host_stats=host_stats,
                    timer_total=timer_total,
                    child_pause=child_pause,
                    run_label=run_label,
                )
            return run_tiered(
                staged=staged,
                clips=run_clips,
                bytes_total=bytes_total,
                batch_size=batch_size,
                dirs=dirs,
                final_read=args.final_read,
                delete_staged_batches=not args.no_delete_staged,
                keep_outputs=args.keep_outputs,
                status=status,
                web_dir=web_dir,
                bench_dir=bench_dir,
                stamp=session_stamp,
                host_stats=host_stats,
                timer_total=timer_total,
                child_pause=child_pause,
                run_label=run_label,
            )

        if args.strategy == "matrix":
            sizes = [int(x) for x in args.batch_sizes.split(",") if x.strip()]
            status["phase"] = "matrix"
            status["matrix"] = {"index": 0, "total": len(sizes), "sizes": sizes}
            write_status(web_dir, status)
            for mi, bs in enumerate(sizes, start=1):
                status["matrix"]["index"] = mi
                write_status(web_dir, status)
                if mi > 1 and not args.no_delete_staged:
                    staged = [
                        p
                        for p in resolve_staged_names(dirs.stage_dir, run_clips)
                        if p.is_file()
                    ]
                    if len(staged) < len(run_clips):
                        status["phase"] = "staging"
                        write_status(web_dir, status)
                        staged, _, _, _ = stage_clips(
                            run_clips,
                            dirs.stage_dir,
                            force=True,
                            wait_pause=lambda: wait_if_paused(web_dir),
                        )
                results_runs.append(run_strategy("tiered", bs))
            payload_strategy = "matrix"
        else:
            payload = run_strategy(args.strategy, args.batch_size)
            results_runs.append(payload)
            payload_strategy = args.strategy

        status["phase"] = "done"
        status["activity"] = "готово"
        write_status(web_dir, status)

        host_load = persist_host_load(bench_dir, web_dir, session_stamp, host_stats)
        result_doc = {
            "collected_at": stamp,
            "bench": "bench2",
            "strategy": payload_strategy,
            "input": status["input"],
            "stage": stage_info,
            "runs": results_runs,
            "host_load": host_load,
            "dirs": {
                "stage_dir": str(dirs.stage_dir),
                "merge_dir": str(dirs.merge_dir),
                "chunks_dir": str(dirs.chunks_dir),
                "publish_dir": str(dirs.publish_dir),
            },
        }
        out_path = bench_dir / f"results_{stamp}.json"
        out_path.write_text(json.dumps(result_doc, indent=2) + "\n", encoding="utf-8")
        latest = bench_dir / "results_latest.json"
        latest.write_text(out_path.read_text(encoding="utf-8"), encoding="utf-8")
        md = bench_dir / "LATEST.md"
        md.write_text(
            f"# Bench2 {stamp}\n\nstrategy: {payload_strategy}\n\n",
            encoding="utf-8",
        )
        clear_bench2_control(web_dir)
        print(json.dumps(result_doc, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        status["phase"] = "error"
        status["error"] = str(exc)
        write_status(web_dir, status)
        return 1
    finally:
        pid_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())