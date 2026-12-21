#!/usr/bin/env python3
"""A/B bench: mp4-merge vs ffmpeg concat -c copy on one Front run.

Stages clips SD→local SSD first (fair merge race), then merges twice.
Metrics/UI → Output/Bench/; stage + merge → internal cache; finished mp4 → move to media …/bench/work/out.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_BENCH_DIR = ROOT / "Output" / "Bench"
INPUT_BENCH_BIN = ROOT / "Input" / "Bench" / "bin"
sys.path.insert(0, str(ROOT / "scripts"))
from bench_host_stats import (  # noqa: E402
    HostMonitor,
    iostat_disk_for_path,
    resolve_monitor_disk,
    samples_to_series,
    write_phase_svg,
)

PHASE_CHART_ID = {
    "staging": "stage",
    "ffmpeg": "ffmpeg",
    "mp4_merge": "mp4_merge",
    "publish": "publish",
}
from autopilot_paths import configured_media_root, sd_card_mount  # noqa: E402
from bench_work import (  # noqa: E402
    RUN_PID,
    ActiveTimer,
    ChildPause,
    bench_paused,
    clear_bench_control,
    media_root,
    prepare_bench_layout,
    publish_bench_output,
    resolve_bench_dirs,
    save_launch_config,
)
from concat_normal_run import (  # noqa: E402
    contiguous_runs,
    list_clips,
    write_concat_list,
)

MP4_MERGE_URL = {
    ("Darwin", "arm64"): (
        "https://github.com/gyroflow/mp4-merge/releases/download/"
        "v0.1.11/mp4_merge-mac-arm64"
    ),
    ("Darwin", "x86_64"): (
        "https://github.com/gyroflow/mp4-merge/releases/download/"
        "v0.1.11/mp4_merge-mac64"
    ),
}

MERGE_PCT_RE = re.compile(r"Merging\.\.\.\s*([\d.]+)%", re.I)


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def write_status(web_dir: Path, payload: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    path = web_dir / "status.json"
    tmp = path.with_suffix(".json.tmp")
    now = time.time()
    payload = {
        **payload,
        "updated_at": _now_stamp(),
        "updated_at_unix": now,
        "runner_pid": os.getpid(),
    }
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def strip_host_series(host_stats: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, block in host_stats.items():
        if not isinstance(block, dict):
            out[name] = block
            continue
        slim = {k: v for k, v in block.items() if k != "series"}
        out[name] = slim
    return out


def _host_phase_package(name: str, block: dict[str, Any], stamp: str, bench_dir: Path) -> tuple[dict, dict, Path | None]:
    data = dict(block)
    series = data.pop("series", [])
    stats_block = {k: v for k, v in data.items() if k != "series"}
    svg_path: Path | None = None
    if series:
        stats_block["series_points"] = len(series)
        svg_rel = f"host_series/results_{stamp}_{name}.svg"
        svg_path = bench_dir / svg_rel
        write_phase_svg(name, series, svg_path)
        stats_block["chart_svg"] = svg_rel
    phase_entry = {
        "stats": stats_block,
        "series": series,
        "duration_s": stats_block.get("duration_s", 0),
    }
    return stats_block, phase_entry, svg_path


def publish_host_series(
    bench_dir: Path,
    web_dir: Path,
    session_stamp: str,
    host_stats: dict[str, Any],
) -> None:
    """Merge all completed phases into series_latest + copy SVGs (also after each phase)."""
    series_dir = bench_dir / "host_series"
    series_dir.mkdir(parents=True, exist_ok=True)
    web_host = web_dir / "host"
    web_host.mkdir(parents=True, exist_ok=True)

    web_latest = web_host / "series_latest.json"
    phases_bundle: dict[str, Any] = {}
    if web_latest.is_file():
        try:
            prev = json.loads(web_latest.read_text(encoding="utf-8"))
            if prev.get("session_stamp") == session_stamp:
                phases_bundle = dict(prev.get("phases") or {})
        except (json.JSONDecodeError, OSError):
            pass

    for name, block in host_stats.items():
        if name == "_meta" or not isinstance(block, dict):
            continue
        stats_block, phase_entry, svg_path = _host_phase_package(
            name, block, session_stamp, bench_dir
        )
        if phase_entry["series"]:
            phases_bundle[name] = phase_entry
        elif name in phases_bundle:
            phases_bundle[name]["stats"] = stats_block
        if svg_path and svg_path.is_file():
            shutil.copy2(svg_path, web_host / f"{name}_latest.svg")

    bundle = {"session_stamp": session_stamp, "collected_at": session_stamp, "phases": phases_bundle}
    bundle_path = series_dir / f"results_{session_stamp}.json"
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
    latest_name = "series_latest.json"
    text = bundle_path.read_text(encoding="utf-8")
    series_dir.joinpath(latest_name).write_text(text, encoding="utf-8")
    web_latest.write_text(text, encoding="utf-8")


def persist_host_load(
    bench_dir: Path,
    web_dir: Path,
    stamp: str,
    host_stats: dict[str, Any],
) -> dict[str, Any]:
    """Write per-phase series JSON + SVG; return host_load for results (no heavy series)."""
    publish_host_series(bench_dir, web_dir, stamp, host_stats)
    stats_out: dict[str, Any] = {}
    for name, block in host_stats.items():
        if not isinstance(block, dict):
            continue
        slim = dict(block)
        slim.pop("series", None)
        stats_out[name] = slim
    stats_out["_meta"] = {
        "series_bundle": f"host_series/results_{stamp}.json",
        "series_latest": "host_series/series_latest.json",
        "web_series": "host/series_latest.json",
    }
    return stats_out


def describe_activity(phase: str, data: dict[str, Any]) -> str:
    if phase == "restarting":
        return str(data.get("message") or "Перезапуск: очистка и новый прогон")
    if phase == "staging":
        st = data.get("stage") or {}
        i, n = st.get("i", 0), st.get("n", 0)
        name = st.get("current_name") or ""
        rate = st.get("copy_mb_s_avg") or st.get("MB_s")
        rate_s = f" · {rate:.1f} MB/s" if isinstance(rate, (int, float)) else ""
        return f"Копирование с SD: клип {i}/{n}{rate_s}" + (f" · {name}" if name else "")
    if phase == "ffmpeg":
        ff = data.get("ffmpeg") or {}
        if ff.get("state") == "running":
            pct = ff.get("pct")
            el = ff.get("elapsed_s")
            mb = ff.get("MB_s")
            parts = ["ffmpeg concat −c copy"]
            if pct is not None:
                parts.append(f"{float(pct):.0f}%")
            if el is not None:
                parts.append(f"{float(el):.0f} с")
            if mb is not None:
                parts.append(f"{float(mb):.1f} MB/s")
            return " · ".join(parts)
        return "ffmpeg: подготовка"
    if phase == "mp4_merge":
        mg = data.get("mp4_merge") or {}
        if mg.get("state") == "running":
            pct = mg.get("pct")
            el = mg.get("elapsed_s")
            parts = ["mp4_merge"]
            if pct is not None:
                parts.append(f"{float(pct):.0f}%")
            if el is not None:
                parts.append(f"{float(el):.0f} с")
            return " · ".join(parts)
        return "mp4_merge: старт"
    if phase == "publish":
        pub = data.get("publish") or {}
        tool = pub.get("tool") or "merge"
        if pub.get("state") == "running":
            pct = pub.get("pct")
            el = pub.get("elapsed_s")
            mb = pub.get("MB_s")
            parts = [f"Публикация на SSD ({tool})"]
            if pct is not None:
                parts.append(f"{float(pct):.0f}%")
            if el is not None:
                parts.append(f"{float(el):.0f} с")
            if mb is not None:
                parts.append(f"{float(mb):.1f} MB/s")
            name = pub.get("file_name")
            if name:
                parts.append(name)
            return " · ".join(parts)
        return "Публикация на SSD"
    if phase == "done":
        return "Готово"
    if phase == "error":
        return "Ошибка: " + str(data.get("error") or "—")
    return "Ожидание запуска бенча"


def ensure_mp4_merge(bin_dir: Path) -> Path:
    dest = bin_dir / "mp4_merge"
    if dest.is_file() and os.access(dest, os.X_OK):
        return dest
    key = (platform.system(), platform.machine())
    url = MP4_MERGE_URL.get(key)
    if not url:
        raise SystemExit(f"no mp4_merge binary URL for {key}")
    bin_dir.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}", file=sys.stderr)
    urllib.request.urlretrieve(url, dest)
    dest.chmod(0o755)
    subprocess.run(["xattr", "-d", "com.apple.quarantine", str(dest)], check=False)
    return dest


def ensure_bench_web(*, open_browser: bool, web_dir: Path, port: int) -> None:
    script = ROOT / "scripts" / "bench_web.py"
    cmd = [
        sys.executable,
        str(script),
        "--web-dir",
        str(web_dir),
        "--port",
        str(port),
        "--ensure",
    ]
    if open_browser:
        cmd.append("--open")
    subprocess.run(cmd, check=False)


def probe_duration(path: Path) -> float | None:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(path),
            ],
            text=True,
        ).strip()
        return float(out)
    except (subprocess.CalledProcessError, ValueError):
        return None


def _out_size(path: Path) -> int:
    partial = path.with_name(path.name + ".partial")
    for p in (path, partial):
        if p.is_file():
            return p.stat().st_size
    return 0


def clear_stage_dir(stage_dir: Path) -> None:
    if not stage_dir.is_dir():
        return
    for p in stage_dir.iterdir():
        if p.is_file():
            p.unlink(missing_ok=True)


def stage_clips(
    clips: list,
    stage_dir: Path,
    *,
    force: bool = False,
    on_progress: Callable[..., None] | None = None,
    wait_pause: Callable[[], None] | None = None,
    elapsed: Callable[[], float] | None = None,
) -> tuple[list[Path], float, int, dict[str, Any]]:
    stage_dir.mkdir(parents=True, exist_ok=True)
    if force:
        clear_stage_dir(stage_dir)
    staged: list[Path] = []
    total = 0
    t0 = time.perf_counter()

    def el() -> float:
        return elapsed() if elapsed else time.perf_counter() - t0

    clip_rates: list[float] = []
    for i, clip in enumerate(clips, 1):
        if wait_pause:
            wait_pause()
        dest = stage_dir / clip.path.name
        clip_mb_s: float | None = None
        reuse = (
            not force
            and dest.is_file()
            and dest.stat().st_size == clip.path.stat().st_size
        )
        if reuse:
            staged.append(dest)
            total += dest.stat().st_size
            print(f"  stage reuse {i}/{len(clips)} {dest.name}", file=sys.stderr)
        else:
            partial = dest.with_suffix(dest.suffix + ".partial")
            partial.unlink(missing_ok=True)
            t_clip = time.perf_counter()
            shutil.copyfile(clip.path, partial)
            partial.replace(dest)
            clip_sec = time.perf_counter() - t_clip
            size = dest.stat().st_size
            staged.append(dest)
            total += size
            if clip_sec > 0:
                clip_mb_s = (size / 1_000_000) / clip_sec
                clip_rates.append(clip_mb_s)
            print(f"  stage {i}/{len(clips)} {dest.name}", file=sys.stderr)
        if on_progress:
            on_progress(
                i,
                len(clips),
                total,
                el(),
                dest.name,
                clip_mb_s=clip_mb_s,
                copy_mb_s_avg=mb_s(total, el()),
            )
    elapsed_total = el()
    copy_stats: dict[str, Any] = {
        "copy_mb_s_avg": round(mb_s(total, elapsed_total) or 0.0, 2),
        "copy_mb_s_max": round(max(clip_rates), 2) if clip_rates else None,
        "copy_mb_s_min": round(min(clip_rates), 2) if clip_rates else None,
        "clips_copied": len(clip_rates),
        "clips_reused": len(clips) - len(clip_rates),
    }
    return staged, elapsed_total, total, copy_stats


class MergeProgress:
    def __init__(
        self,
        out: Path,
        bytes_total: int,
        *,
        active_timer: ActiveTimer | None = None,
    ) -> None:
        self.out = out
        self.bytes_total = max(bytes_total, 1)
        self.elapsed_s = 0.0
        self.out_bytes = 0
        self.pct: float | None = None
        self._active_timer = active_timer
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def _poll(self) -> None:
        t0 = time.perf_counter()
        while not self._stop.is_set():
            if self._active_timer is not None:
                self.elapsed_s = self._active_timer.elapsed()
            else:
                self.elapsed_s = time.perf_counter() - t0
            self.out_bytes = _out_size(self.out)
            if self.pct is None and self.bytes_total:
                est = min(99.0, (self.out_bytes / self.bytes_total) * 100)
                self._est_pct = est
            time.sleep(0.5)

    def set_pct_from_stderr(self, pct: float) -> None:
        self.pct = pct


def run_ffmpeg(
    staged: list[Path],
    out: Path,
    bytes_total: int,
    *,
    shared_prog: dict[str, MergeProgress] | None = None,
    active_timer: ActiveTimer | None = None,
    child_pause: ChildPause | None = None,
    wait_pause: Callable[[], None] | None = None,
) -> tuple[float, list[str], MergeProgress]:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    progress = MergeProgress(out, bytes_total, active_timer=active_timer)
    if shared_prog is not None:
        shared_prog["prog"] = progress
    with tempfile.NamedTemporaryFile("w", suffix=".ffconcat", delete=False) as tf:
        list_path = Path(tf.name)
    try:

        class _C:
            def __init__(self, p: Path) -> None:
                self.path = p

        write_concat_list([_C(p) for p in staged], list_path)
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out),
        ]
        progress.start()
        proc = subprocess.Popen(cmd)
        if child_pause is not None:
            child_pause.set_proc(proc)
        while proc.poll() is None:
            if wait_pause:
                wait_pause()
            time.sleep(0.25)
        rc = proc.wait()
        if child_pause is not None:
            child_pause.set_proc(None)
        if rc != 0:
            raise subprocess.CalledProcessError(rc, cmd)
        sec = active_timer.elapsed() if active_timer else progress.elapsed_s
        progress.stop()
        progress.out_bytes = _out_size(out)
        progress.pct = 100.0
        return sec, cmd, progress
    finally:
        progress.stop()
        list_path.unlink(missing_ok=True)


def run_mp4_merge(
    tool: Path,
    staged: list[Path],
    out: Path,
    bytes_total: int,
    *,
    shared_prog: dict[str, MergeProgress] | None = None,
    active_timer: ActiveTimer | None = None,
    child_pause: ChildPause | None = None,
    wait_pause: Callable[[], None] | None = None,
) -> tuple[float, list[str], MergeProgress]:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    cmd = [str(tool), *[str(p) for p in staged], "--out", str(out)]
    progress = MergeProgress(out, bytes_total, active_timer=active_timer)
    if shared_prog is not None:
        shared_prog["prog"] = progress
    progress.start()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    if child_pause is not None:
        child_pause.set_proc(proc)
    assert proc.stdout is not None
    for line in proc.stdout:
        if wait_pause:
            wait_pause()
        m = MERGE_PCT_RE.search(line)
        if m:
            progress.set_pct_from_stderr(float(m.group(1)))
    rc = proc.wait()
    if child_pause is not None:
        child_pause.set_proc(None)
    sec = active_timer.elapsed() if active_timer else progress.elapsed_s
    progress.stop()
    progress.out_bytes = _out_size(out)
    progress.pct = 100.0 if rc == 0 else progress.pct
    if rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)
    return sec, cmd, progress


def mb_s(nbytes: int, seconds: float) -> float | None:
    if seconds <= 0:
        return None
    return (nbytes / 1_000_000) / seconds


def tool_row(
    *,
    state: str,
    seconds: float | None = None,
    MB_s: float | None = None,
    out_bytes: int = 0,
    pct: float | None = None,
    elapsed_s: float | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"state": state, "out_bytes": out_bytes}
    if seconds is not None:
        row["seconds"] = round(seconds, 3)
    if MB_s is not None:
        row["MB_s"] = round(MB_s, 2)
    if pct is not None:
        row["pct"] = round(pct, 1)
    if elapsed_s is not None:
        row["elapsed_s"] = round(elapsed_s, 3)
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mount", default=sd_card_mount())
    ap.add_argument("--camera", choices=("Front", "Back"), default="Front")
    ap.add_argument("--run", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--bench-dir", type=Path, default=OUTPUT_BENCH_DIR)
    ap.add_argument("--web-dir", type=Path, default=OUTPUT_BENCH_DIR)
    ap.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="legacy parent for out/ (and staged/ only if bench.split_stage_out=false)",
    )
    ap.add_argument(
        "--stage-dir",
        type=Path,
        default=None,
        help="SD staging cache (default: ~/Library/Caches/…/bench/work/staged)",
    )
    ap.add_argument(
        "--merge-dir",
        type=Path,
        default=None,
        help="internal merge workspace (default: cache …/bench/work/out)",
    )
    ap.add_argument(
        "--publish-dir",
        type=Path,
        default=None,
        help="external archive for finished mp4 (default: media …/bench/work/out)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="alias for --publish-dir (legacy)",
    )
    ap.add_argument("--skip-stage", action="store_true")
    ap.add_argument(
        "--restage-each",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="full SD→stage cache copy before every merge (same input cache for both)",
    )
    ap.add_argument(
        "--first",
        choices=("ffmpeg", "mp4_merge"),
        default="ffmpeg",
        help="which merge runs first after stage (default: ffmpeg)",
    )
    ap.add_argument(
        "--keep-outputs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="keep merged mp4 in work/out (default: keep)",
    )
    ap.add_argument("--open", action="store_true", help="serve Output/Bench and open bench.html")
    ap.add_argument("--web-port", type=int, default=8791)
    args = ap.parse_args()

    bench_dir: Path = args.bench_dir
    web_dir: Path = args.web_dir
    bench_dirs = resolve_bench_dirs(
        work_dir=args.work_dir,
        stage_dir=args.stage_dir,
        merge_dir=args.merge_dir,
        publish_dir=args.publish_dir,
        out_dir=args.out_dir,
    )
    prepare_bench_layout(bench_dirs)
    stage_dir = bench_dirs.stage_dir
    merge_dir = bench_dirs.merge_dir
    publish_dir = bench_dirs.publish_dir
    out_dir = merge_dir
    work_dir = bench_dirs.work_dir
    bin_dir = INPUT_BENCH_BIN

    # Always ensure HTTP server so dashboard works even if prior process died.
    ensure_bench_web(
        open_browser=bool(args.open),
        web_dir=web_dir,
        port=args.web_port,
    )

    bench_session = _now_stamp()
    save_launch_config(
        web_dir,
        {
            "mount": args.mount,
            "camera": args.camera,
            "run": args.run,
            "limit": args.limit,
            "keep_outputs": bool(args.keep_outputs),
            "first": args.first,
            "restage_each": bool(args.restage_each),
            "bench_dir": str(bench_dir),
            "work_dir": str(work_dir),
            "stage_dir": str(stage_dir),
            "merge_dir": str(merge_dir),
            "publish_dir": str(publish_dir),
            "out_dir": str(publish_dir),
        },
    )
    run_pid_path = web_dir / RUN_PID
    run_pid_path.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    clear_bench_control(web_dir)
    bench_active = ActiveTimer()
    session_timer = ActiveTimer()
    child_pause = ChildPause()

    status_base: dict[str, Any] = {
        "phase": "idle",
        "bench_session": bench_session,
        "run": args.run,
        "camera": args.camera,
        "media_root": str(media_root()),
        "media_root_configured": str(configured_media_root()),
        "work_dir": str(work_dir),
        "stage_dir": str(stage_dir),
        "merge_dir": str(merge_dir),
        "publish_dir": str(publish_dir),
        "out_dir": str(publish_dir),
        "sd_mount": args.mount,
        "first": args.first,
        "restage_each": bool(args.restage_each),
        "merge_order": (
            [args.first, "mp4_merge" if args.first == "ffmpeg" else "ffmpeg"]
        ),
        "clips_total": 0,
        "bytes_total": 0,
        "stage_skipped": False,
        "stage": {},
        "ffmpeg": tool_row(state="pending"),
        "mp4_merge": tool_row(state="pending"),
        "host_stats": {},
    }

    host_stats: dict[str, Any] = {}
    active_mon: HostMonitor | None = None
    last_host_live_write = 0.0
    sd_disk = iostat_disk_for_path(Path(args.mount))
    stage_ssd_disk = iostat_disk_for_path(stage_dir)
    out_ssd_disk = iostat_disk_for_path(out_dir)

    def service_pause(tick: Callable[[], None]) -> None:
        while bench_paused(web_dir):
            bench_active.pause()
            session_timer.pause()
            child_pause.freeze()
            tick()
            time.sleep(0.4)
        bench_active.resume()
        session_timer.resume()
        child_pause.thaw()

    def push(phase: str, **extra: Any) -> None:
        nonlocal last_host_live_write
        paused = bench_paused(web_dir)
        total_el = round(session_timer.elapsed(), 2)
        payload = {
            **status_base,
            "phase": phase,
            "paused": paused,
            "total_elapsed_s": total_el,
            "host_stats": strip_host_series(host_stats),
            **extra,
        }
        if paused and "activity" not in extra:
            payload["activity"] = "⏸ пауза"
        else:
            payload["activity"] = extra.get("activity") or describe_activity(phase, payload)
        if active_mon and active_mon.current:
            host_row = {
                **active_mon.current,
                "disk": active_mon.disk,
            }
            if active_mon.disk_secondary:
                host_row["disk_secondary"] = active_mon.disk_secondary
            payload["host"] = host_row
        chart_phase = PHASE_CHART_ID.get(phase)
        if (
            chart_phase
            and active_mon
            and active_mon.samples
            and not paused
        ):
            now = time.time()
            if now - last_host_live_write >= 1.0:
                last_host_live_write = now
                series = samples_to_series(active_mon.samples)
                payload["host_live"] = {
                    "phase": chart_phase,
                    "duration_s": series[-1]["t_s"] if series else 0,
                    "series": series,
                }
        write_status(web_dir, payload)

    def begin_host_phase(
        watch: Path,
        disk: str,
        disk_secondary: str | None = None,
    ) -> HostMonitor:
        nonlocal active_mon
        mon = HostMonitor(
            watch_path=watch,
            disk=disk,
            disk_secondary=disk_secondary,
            interval=1.0,
            paused_check=lambda: bench_paused(web_dir),
        )
        active_mon = mon
        mon.start()
        return mon

    def end_host_phase(mon: HostMonitor | None, name: str) -> None:
        nonlocal active_mon
        if mon is None:
            return
        host_stats[name] = mon.stop()
        status_base["host_stats"] = strip_host_series(host_stats)
        publish_host_series(bench_dir, web_dir, bench_session, host_stats)
        active_mon = None

    try:
        folder = Path(args.mount) / "Normal" / args.camera
        if not folder.is_dir():
            push("error", error=f"missing {folder}")
            return 1

        runs = contiguous_runs(list_clips(folder))
        if args.run < 0 or args.run >= len(runs):
            push("error", error=f"run {args.run} out of range")
            return 1
        clips = runs[args.run]
        if args.limit and args.limit > 0:
            clips = clips[: args.limit]

        expected_bytes = sum(c.path.stat().st_size for c in clips)
        status_base["clips_total"] = len(clips)
        status_base["bytes_total"] = expected_bytes
        clip_files_meta = [
            {
                "name": c.path.name,
                "bytes": c.path.stat().st_size,
                "seq": c.seq,
            }
            for c in clips
        ]
        status_base["input"] = {
            "run": args.run,
            "camera": args.camera,
            "clips": len(clips),
            "bytes": expected_bytes,
            "first": clips[0].path.name,
            "last": clips[-1].path.name,
            "clip_files": clip_files_meta,
        }

        print(
            f"run[{args.run}] {len(clips)} clips  ~{expected_bytes/1e9:.2f} GB",
            file=sys.stderr,
        )

        copy_stats: dict[str, Any] = {}
        stage_by_merge: dict[str, Any] = {}
        stage_sec_total = 0.0
        stage_sec = 0.0
        stage_bytes = 0
        staged: list[Path] = []
        restage_each = bool(args.restage_each)
        if restage_each and args.skip_stage:
            print(
                "note: --restage-each ignores --skip-stage (need full SD copy)",
                file=sys.stderr,
            )

        def do_stage(*, force: bool, for_tool: str | None = None) -> None:
            nonlocal staged, stage_sec, stage_bytes, copy_stats, stage_sec_total
            label = f" before {for_tool}" if for_tool else ""
            print(f"stage SD→cache{label} (force={force}) …", file=sys.stderr)
            bench_active.reset()
            push(
                "staging",
                stage={"i": 0, "n": len(clips), "bytes_done": 0},
                activity=(
                    f"stage: полная копия с SD перед {for_tool}…"
                    if for_tool
                    else "stage: копирование с SD…"
                ),
                restage_for=for_tool,
            )
            stage_mon = begin_host_phase(stage_dir, sd_disk, stage_ssd_disk)

            def stage_pause_tick() -> None:
                st = dict(status_base.get("stage") or {})
                st["elapsed_s"] = round(bench_active.elapsed(), 3)
                push("staging", stage=st, restage_for=for_tool)

            def on_stage(
                i: int,
                n: int,
                bytes_done: int,
                elapsed: float,
                name: str,
                *,
                clip_mb_s: float | None = None,
                copy_mb_s_avg: float | None = None,
            ) -> None:
                push(
                    "staging",
                    stage={
                        "i": i,
                        "n": n,
                        "bytes_done": bytes_done,
                        "elapsed_s": round(elapsed, 3),
                        "MB_s": round(copy_mb_s_avg or mb_s(bytes_done, elapsed) or 0.0, 2),
                        "copy_mb_s_clip": round(clip_mb_s, 2) if clip_mb_s else None,
                        "copy_mb_s_avg": round(copy_mb_s_avg or 0.0, 2) if copy_mb_s_avg else None,
                        "current_name": name,
                        "sd_disk": sd_disk,
                        "ssd_disk": stage_ssd_disk,
                        "sd_iostat": resolve_monitor_disk(sd_disk),
                        "ssd_iostat": resolve_monitor_disk(stage_ssd_disk),
                        "for_tool": for_tool,
                    },
                    restage_for=for_tool,
                )

            try:
                staged, stage_sec, stage_bytes, copy_stats = stage_clips(
                    clips,
                    stage_dir,
                    force=force,
                    on_progress=on_stage,
                    wait_pause=lambda: service_pause(stage_pause_tick),
                    elapsed=bench_active.elapsed,
                )
            finally:
                end_host_phase(stage_mon, "stage")
            if copy_stats and host_stats.get("stage"):
                host_stats["stage"] = {**host_stats["stage"], **copy_stats}
                if for_tool:
                    host_stats[f"stage_{for_tool}"] = {
                        k: (list(v) if k == "series" and isinstance(v, list) else v)
                        for k, v in host_stats["stage"].items()
                    }
                status_base["host_stats"] = host_stats
            stage_done = {
                "i": len(clips),
                "n": len(clips),
                "seconds": round(stage_sec, 3),
                "MB_s": copy_stats.get("copy_mb_s_avg")
                or round(mb_s(stage_bytes, stage_sec) or 0.0, 2),
                "for_tool": for_tool,
                **copy_stats,
            }
            status_base["stage_done"] = stage_done
            stage_sec_total += stage_sec
            if for_tool:
                stage_by_merge[for_tool] = dict(stage_done)

        if restage_each:
            status_base["stage_skipped"] = False
            # Stage happens immediately before each merge (identical SD→SSD warm-up).
        elif args.skip_stage:
            staged_paths = sorted(stage_dir.glob("*.MP4")) + sorted(stage_dir.glob("*.mp4"))
            by_name = {p.name: p for p in staged_paths}
            ordered = [by_name[c.path.name] for c in clips if c.path.name in by_name]
            if len(ordered) != len(clips):
                push("error", error="staged incomplete")
                return 1
            stage_sec = 0.0
            stage_bytes = sum(p.stat().st_size for p in ordered)
            staged = ordered
            status_base["stage_skipped"] = True
            stage_done = {
                "i": len(clips),
                "n": len(clips),
                "skipped": True,
                "seconds": 0,
            }
            status_base["stage_done"] = stage_done
            host_stats["stage"] = {"skipped": True}
            push("ffmpeg", stage=stage_done)
        else:
            do_stage(force=False)

        mp4_merge_tool = ensure_mp4_merge(bin_dir)
        ffmpeg_out = merge_dir / f"ffmpeg_run{args.run}_{len(clips)}.mp4"
        merge_out = merge_dir / f"mp4merge_run{args.run}_{len(clips)}.mp4"
        ffmpeg_result: Path | None = None
        merge_result: Path | None = None

        def publish_row(**fields: Any) -> dict[str, Any]:
            base = {"state": "pending"}
            base.update(fields)
            return base

        def finalize_merge_output(local: Path, tool: str) -> Path | None:
            if not local.is_file():
                return None
            if not args.keep_outputs:
                local.unlink(missing_ok=True)
                return None
            if publish_dir.resolve() == merge_dir.resolve():
                return local
            total_bytes = local.stat().st_size
            prog = {"done": 0, "total": total_bytes, "elapsed": 0.0}

            def publish_tick() -> None:
                d, t, el = prog["done"], prog["total"], prog["elapsed"]
                pct_v = min(99.0, (d / t) * 100) if t else 0.0
                push(
                    "publish",
                    publish=publish_row(
                        state="running",
                        tool=tool,
                        file_name=local.name,
                        bytes_total=t,
                        bytes_done=d,
                        pct=round(pct_v, 1),
                        elapsed_s=round(el, 3),
                        MB_s=round(mb_s(d, el) or 0.0, 2) if el else None,
                    ),
                    ffmpeg=ff_done_row(),
                    mp4_merge=mg_done_row(),
                )

            last_pub_push = 0.0

            def on_progress(done: int, total: int, elapsed: float) -> None:
                nonlocal last_pub_push
                prog["done"] = done
                prog["total"] = total
                prog["elapsed"] = elapsed
                now = time.time()
                if done >= total or now - last_pub_push >= 0.25:
                    last_pub_push = now
                    publish_tick()

            def wait_pub_pause() -> None:
                service_pause(publish_tick)

            push(
                "publish",
                publish=publish_row(
                    state="running",
                    tool=tool,
                    file_name=local.name,
                    bytes_total=total_bytes,
                    bytes_done=0,
                    pct=0.0,
                    elapsed_s=0.0,
                ),
                ffmpeg=ff_done_row(),
                mp4_merge=mg_done_row(),
            )
            dest = publish_bench_output(
                local,
                publish_dir,
                on_progress=on_progress,
                wait_pause=wait_pub_pause,
            )
            push(
                "publish",
                publish=publish_row(
                    state="done",
                    tool=tool,
                    file_name=dest.name,
                    bytes_total=total_bytes,
                    bytes_done=total_bytes,
                    pct=100.0,
                    elapsed_s=round(prog["elapsed"], 3),
                    MB_s=round(mb_s(total_bytes, prog["elapsed"]) or 0.0, 2),
                ),
                ffmpeg=ff_done_row(),
                mp4_merge=mg_done_row(),
            )
            return dest

        ff_sec, ff_cmd = 0.0, []
        mg_sec, mg_cmd = 0.0, []
        ff_done = False
        mg_done = False

        def ff_done_row() -> dict[str, Any]:
            if not ff_done:
                return tool_row(state="pending")
            out_b = 0
            if ffmpeg_result and ffmpeg_result.is_file():
                out_b = ffmpeg_result.stat().st_size
            else:
                out_b = _out_size(ffmpeg_out)
            return tool_row(
                state="done",
                seconds=ff_sec,
                MB_s=mb_s(stage_bytes, ff_sec),
                out_bytes=out_b,
                pct=100.0,
            )

        def mg_done_row() -> dict[str, Any]:
            if not mg_done:
                return tool_row(state="pending")
            out_b = 0
            if merge_result and merge_result.is_file():
                out_b = merge_result.stat().st_size
            else:
                out_b = _out_size(merge_out)
            return tool_row(
                state="done",
                seconds=mg_sec,
                MB_s=mb_s(stage_bytes, mg_sec),
                out_bytes=out_b,
                pct=100.0,
            )

        def run_ffmpeg_phase() -> None:
            nonlocal ff_sec, ff_cmd, ff_done, ffmpeg_result
            print("ffmpeg concat -c copy …", file=sys.stderr)
            bench_active.reset()
            push(
                "ffmpeg",
                stage=status_base.get("stage_done", {}),
                activity="ffmpeg: список concat и старт процесса…",
                ffmpeg=tool_row(state="running", out_bytes=0, pct=0.0, elapsed_s=0.0),
                mp4_merge=mg_done_row(),
            )

            ff_watch: dict[str, Any] = {"stop": False}

            def watch_ffmpeg() -> None:
                while not ff_watch["stop"]:
                    if bench_paused(web_dir):
                        time.sleep(0.5)
                        continue
                    prog = ff_watch.get("prog")
                    other = mg_done_row()
                    if prog:
                        pct = prog.pct
                        if pct is None:
                            pct = min(99.0, (prog.out_bytes / stage_bytes) * 100)
                        push(
                            "ffmpeg",
                            stage=status_base.get("stage_done", {}),
                            ffmpeg=tool_row(
                                state="running",
                                out_bytes=prog.out_bytes,
                                pct=pct,
                                elapsed_s=prog.elapsed_s,
                                MB_s=mb_s(stage_bytes, prog.elapsed_s),
                            ),
                            mp4_merge=other,
                        )
                    else:
                        push(
                            "ffmpeg",
                            stage=status_base.get("stage_done", {}),
                            activity="ffmpeg: подготовка concat…",
                            ffmpeg=tool_row(state="running", out_bytes=0, pct=0.0),
                            mp4_merge=other,
                        )
                    time.sleep(0.5)

            def ff_pause_tick() -> None:
                prog = ff_watch.get("prog")
                row = tool_row(state="running", out_bytes=0, pct=0.0)
                if prog:
                    pct = prog.pct
                    if pct is None:
                        pct = min(99.0, (prog.out_bytes / stage_bytes) * 100)
                    row = tool_row(
                        state="running",
                        out_bytes=prog.out_bytes,
                        pct=pct,
                        elapsed_s=prog.elapsed_s,
                        MB_s=mb_s(stage_bytes, prog.elapsed_s),
                    )
                push(
                    "ffmpeg",
                    stage=status_base.get("stage_done", {}),
                    ffmpeg=row,
                    mp4_merge=mg_done_row(),
                )

            ff_mon = begin_host_phase(out_dir, out_ssd_disk)
            watcher = threading.Thread(target=watch_ffmpeg, daemon=True)
            watcher.start()
            try:
                ff_sec, ff_cmd, _ff_prog = run_ffmpeg(
                    staged,
                    ffmpeg_out,
                    stage_bytes,
                    shared_prog=ff_watch,
                    active_timer=bench_active,
                    child_pause=child_pause,
                    wait_pause=lambda: service_pause(ff_pause_tick),
                )
            finally:
                ff_watch["stop"] = True
                watcher.join(timeout=2)
                end_host_phase(ff_mon, "ffmpeg")
            ff_done = True
            ffmpeg_result = finalize_merge_output(ffmpeg_out, "ffmpeg")
            if ffmpeg_result:
                print(
                    f"  ffmpeg {ff_sec:.2f}s → {ffmpeg_result}",
                    file=sys.stderr,
                )
            else:
                print(f"  ffmpeg {ff_sec:.2f}s", file=sys.stderr)

        def run_mp4_merge_phase() -> None:
            nonlocal mg_sec, mg_cmd, mg_done, merge_result
            print("mp4_merge …", file=sys.stderr)
            bench_active.reset()
            push(
                "mp4_merge",
                stage=status_base.get("stage_done", {}),
                activity="mp4_merge: запуск…",
                ffmpeg=ff_done_row(),
                mp4_merge=tool_row(state="running", out_bytes=0, pct=0.0),
            )

            mg_watch: dict[str, Any] = {"stop": False}

            def watch_merge() -> None:
                while not mg_watch["stop"]:
                    if bench_paused(web_dir):
                        time.sleep(0.5)
                        continue
                    prog = mg_watch.get("prog")
                    other = ff_done_row()
                    if prog:
                        push(
                            "mp4_merge",
                            ffmpeg=other,
                            mp4_merge=tool_row(
                                state="running",
                                out_bytes=prog.out_bytes,
                                pct=prog.pct,
                                elapsed_s=prog.elapsed_s,
                                MB_s=mb_s(stage_bytes, prog.elapsed_s),
                            ),
                        )
                    else:
                        push(
                            "mp4_merge",
                            activity="mp4_merge: инициализация…",
                            ffmpeg=other,
                            mp4_merge=tool_row(state="running", out_bytes=0, pct=0.0),
                        )
                    time.sleep(0.5)

            def mg_pause_tick() -> None:
                prog = mg_watch.get("prog")
                row = tool_row(state="running", out_bytes=0, pct=0.0)
                if prog:
                    row = tool_row(
                        state="running",
                        out_bytes=prog.out_bytes,
                        pct=prog.pct,
                        elapsed_s=prog.elapsed_s,
                        MB_s=mb_s(stage_bytes, prog.elapsed_s),
                    )
                push(
                    "mp4_merge",
                    ffmpeg=ff_done_row(),
                    mp4_merge=row,
                )

            mg_mon = begin_host_phase(out_dir, out_ssd_disk)
            mg_watcher = threading.Thread(target=watch_merge, daemon=True)
            mg_watcher.start()
            try:
                mg_sec, mg_cmd, _mg_prog = run_mp4_merge(
                    mp4_merge_tool,
                    staged,
                    merge_out,
                    stage_bytes,
                    shared_prog=mg_watch,
                    active_timer=bench_active,
                    child_pause=child_pause,
                    wait_pause=lambda: service_pause(mg_pause_tick),
                )
            finally:
                mg_watch["stop"] = True
                mg_watcher.join(timeout=2)
                end_host_phase(mg_mon, "mp4_merge")
            mg_done = True
            merge_result = finalize_merge_output(merge_out, "mp4_merge")
            if merge_result:
                print(
                    f"  mp4_merge {mg_sec:.2f}s → {merge_result}",
                    file=sys.stderr,
                )
            else:
                print(f"  mp4_merge {mg_sec:.2f}s", file=sys.stderr)

        merge_order = (
            ["ffmpeg", "mp4_merge"]
            if args.first == "ffmpeg"
            else ["mp4_merge", "ffmpeg"]
        )
        print(
            f"merge order: {' → '.join(merge_order)}"
            + (" · restage SD before each" if restage_each else " · after single stage"),
            file=sys.stderr,
        )
        for tool_name in merge_order:
            if restage_each:
                do_stage(force=True, for_tool=tool_name)
            if tool_name == "ffmpeg":
                run_ffmpeg_phase()
            else:
                run_mp4_merge_phase()
        if restage_each:
            stage_sec = stage_sec_total

        ff_dur = probe_duration(ffmpeg_out)
        mg_dur = probe_duration(merge_out)
        src_dur = sum(probe_duration(p) or 0.0 for p in staged)

        winner = (
            "ffmpeg"
            if ff_sec < mg_sec
            else "mp4_merge"
            if mg_sec < ff_sec
            else "tie"
        )
        speedup = round(ff_sec / mg_sec, 3) if mg_sec else None

        stamp = bench_session
        host_load_saved = persist_host_load(bench_dir, web_dir, stamp, host_stats)

        result = {
            "collected_at": stamp,
            "host_machine": {
                "system": platform.system(),
                "machine": platform.machine(),
                "ffmpeg": shutil.which("ffmpeg"),
                "mp4_merge": str(mp4_merge_tool),
            },
            "host_load": host_load_saved,
            "input": {
                "mount": args.mount,
                "camera": args.camera,
                "run": args.run,
                "clips": len(clips),
                "seq_first": clips[0].seq,
                "seq_last": clips[-1].seq,
                "first": clips[0].path.name,
                "last": clips[-1].path.name,
                "bytes": stage_bytes,
                "clip_files": clip_files_meta,
                "source_duration_sec_sum": round(src_dur, 3) if src_dur else None,
            },
            "stage": {
                "seconds": round(stage_sec, 3),
                "MB_s": round(mb_s(stage_bytes, stage_sec) or 0.0, 2) if stage_sec else None,
                "skipped": bool(args.skip_stage) and not restage_each,
                "restage_each": restage_each,
                "dir": str(stage_dir),
                "sd_disk": sd_disk,
                "ssd_disk": stage_ssd_disk,
                **(
                    {"by_merge": stage_by_merge}
                    if stage_by_merge
                    else {}
                ),
                **(
                    copy_stats
                    if (restage_each or not args.skip_stage)
                    else {"note": "no copy measurement (--skip-stage)"}
                ),
            },
            "ffmpeg": {
                "seconds": round(ff_sec, 3),
                "MB_s": round(mb_s(stage_bytes, ff_sec) or 0.0, 2),
                "out_bytes": (
                    ffmpeg_result.stat().st_size
                    if ffmpeg_result and ffmpeg_result.is_file()
                    else 0
                ),
                "duration_sec": ff_dur,
                "cmd": ff_cmd,
                "merge_path": str(ffmpeg_out),
                "path": str(ffmpeg_result) if ffmpeg_result else None,
            },
            "mp4_merge": {
                "seconds": round(mg_sec, 3),
                "MB_s": round(mb_s(stage_bytes, mg_sec) or 0.0, 2),
                "out_bytes": (
                    merge_result.stat().st_size
                    if merge_result and merge_result.is_file()
                    else 0
                ),
                "duration_sec": mg_dur,
                "cmd": mg_cmd[:3] + ["…", mg_cmd[-2], mg_cmd[-1]],
                "merge_path": str(merge_out),
                "path": str(merge_result) if merge_result else None,
            },
            "merge_dir": str(merge_dir),
            "publish_dir": str(publish_dir),
            "winner_merge": winner,
            "speedup_mp4_merge_vs_ffmpeg": speedup,
            "first": args.first,
            "restage_each": restage_each,
            "merge_order": merge_order,
            "bench_total": {
                "elapsed_s": round(session_timer.elapsed(), 3),
                "stage_s": round(stage_sec, 3),
                "ffmpeg_s": round(ff_sec, 3),
                "mp4_merge_s": round(mg_sec, 3),
                "sum_phases_s": round(stage_sec + ff_sec + mg_sec, 3),
            },
        }

        bench_dir.mkdir(parents=True, exist_ok=True)
        json_path = bench_dir / f"results_{stamp}.json"
        latest_json = bench_dir / "results_latest.json"
        latest_md = bench_dir / "LATEST.md"
        json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        latest_json.write_text(json_path.read_text(encoding="utf-8"), encoding="utf-8")
        if bench_dir.resolve() != web_dir.resolve():
            shutil.copy2(latest_json, web_dir / "results_latest.json")

        latest_md.write_text(
            "\n".join(
                [
                    f"# Bench latest ({stamp})",
                    "",
                    f"- run `{args.run}` · {args.camera} · **{len(clips)} clips** · "
                    f"{stage_bytes/1e9:.2f} GB staged",
                    f"- stage: **{stage_sec:.1f}s**"
                    + (
                        f" ({result['stage']['MB_s']} MB/s)"
                        if stage_sec
                        else " (reused)"
                    ),
                    f"- **ffmpeg**: **{ff_sec:.2f}s** · {result['ffmpeg']['MB_s']} MB/s · dur={ff_dur}",
                    f"- **mp4_merge**: **{mg_sec:.2f}s** · {result['mp4_merge']['MB_s']} MB/s · dur={mg_dur}",
                    f"- winner: **{winner}** (ratio {speedup})",
                    f"- web: [Output/Bench/bench.html](../Output/Bench/bench.html)",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        push(
            "done",
            result_summary={
                "winner": winner,
                "speedup": speedup,
                "ffmpeg_seconds": round(ff_sec, 3),
                "mp4_merge_seconds": round(mg_sec, 3),
                "ffmpeg_MB_s": result["ffmpeg"]["MB_s"],
                "mp4_merge_MB_s": result["mp4_merge"]["MB_s"],
                "duration_sec": ff_dur,
                "host_load": host_load_saved,
            },
            ffmpeg=tool_row(
                state="done",
                seconds=ff_sec,
                MB_s=mb_s(stage_bytes, ff_sec),
                pct=100.0,
            ),
            mp4_merge=tool_row(
                state="done",
                seconds=mg_sec,
                MB_s=mb_s(stage_bytes, mg_sec),
                pct=100.0,
            ),
        )

        print(json.dumps(result, indent=2))
        print(f"wrote {json_path}", file=sys.stderr)

        return 0

    except Exception as exc:  # noqa: BLE001
        push("error", error=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        # Only remove our own pid — a restart may have already spawned a new runner
        # that reuses the same path; unlinking blindly races and confuses the dashboard.
        try:
            if run_pid_path.is_file():
                cur = int(run_pid_path.read_text(encoding="utf-8").strip())
                if cur == os.getpid():
                    run_pid_path.unlink(missing_ok=True)
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    raise SystemExit(main())