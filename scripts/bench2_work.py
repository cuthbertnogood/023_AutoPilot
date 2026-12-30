#!/usr/bin/env python3
"""Bench2 work dirs, launch/restart, publish chunks (tiered merge research)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from autopilot_paths import (  # noqa: E402
    bench2_share_stage_with_bench1,
    configured_bench2_chunks_dir,
    configured_bench2_merge_out_dir,
    configured_bench2_publish_dir,
    configured_bench2_stage_dir,
    configured_bench2_work_dir,
    sd_card_mount,
)
from bench_work import (  # noqa: E402
    clean_bench_dirs,
    enable_kingston_bench_writes_env,
    guard_no_kingston_write,
    prepare_bench_out_volume,
    under_kingston_data,
)

OUTPUT_BENCH2_DIR = ROOT / "Output" / "Bench2"
BENCH2_SCRIPT = ROOT / "scripts" / "bench2_tiered_merge.py"
RUN_PID = "bench2_run.pid"
LAUNCH_FILE = "bench2_launch.json"
RUN_LOG = "bench2_run.log"
CONTROL_FILE = "bench2_control.json"
DEFAULT_MOUNT = sd_card_mount()
DEFAULT_BATCH_SIZES = [5, 10, 15]

BENCH2_ACTIVE_PHASES = frozenset(
    {
        "staging",
        "mini_merge",
        "chunk_publish",
        "final_merge",
        "publish",
        "matrix",
        "restarting",
    }
)


@dataclass(frozen=True)
class Bench2Dirs:
    stage_dir: Path
    merge_dir: Path
    chunks_dir: Path
    publish_dir: Path

    @property
    def out_dir(self) -> Path:
        return self.publish_dir

    @property
    def work_dir(self) -> Path:
        return self.publish_dir.parent


def _guard(path: Path, *, what: str) -> Path:
    if under_kingston_data(path):
        enable_kingston_bench_writes_env()
    guard_no_kingston_write(path, what=what)
    return path


def resolve_bench2_dirs(
    *,
    stage_dir: Path | None = None,
    merge_dir: Path | None = None,
    chunks_dir: Path | None = None,
    publish_dir: Path | None = None,
    from_launch: Any = None,
) -> Bench2Dirs:
    launch: dict[str, Any] = {}
    if isinstance(from_launch, dict):
        launch = from_launch

    def _lp(key: str) -> Path | None:
        raw = launch.get(key)
        if not raw or not str(raw).strip():
            return None
        return Path(str(raw)).expanduser().resolve()

    sd = stage_dir or _lp("stage_dir") or configured_bench2_stage_dir().expanduser().resolve()
    md = merge_dir or _lp("merge_dir") or configured_bench2_merge_out_dir().expanduser().resolve()
    cd = chunks_dir or _lp("chunks_dir") or configured_bench2_chunks_dir().expanduser().resolve()
    pd = publish_dir or _lp("publish_dir") or _lp("out_dir")
    if pd is None:
        pd = configured_bench2_publish_dir().expanduser().resolve()
    return Bench2Dirs(
        _guard(sd, what="bench2 stage_dir"),
        _guard(md, what="bench2 merge_dir"),
        _guard(cd, what="bench2 chunks_dir"),
        _guard(pd, what="bench2 publish_dir"),
    )


def resolve_bench2_dirs_configured() -> Bench2Dirs:
    return resolve_bench2_dirs()


def prepare_bench2_layout(dirs: Bench2Dirs) -> None:
    dirs.stage_dir.mkdir(parents=True, exist_ok=True)
    dirs.merge_dir.mkdir(parents=True, exist_ok=True)
    prepare_bench_out_volume(dirs.chunks_dir)
    prepare_bench_out_volume(dirs.publish_dir)


def publish_bench2_output(src: Path, publish_dir: Path) -> Path:
    import shutil

    src = src.expanduser().resolve()
    publish_dir = publish_dir.expanduser().resolve()
    prepare_bench_out_volume(publish_dir)
    dest = publish_dir / src.name
    if dest.exists():
        dest.unlink()
    src_size = src.stat().st_size
    shutil.copy2(src, dest)
    if dest.stat().st_size != src_size:
        raise RuntimeError(f"bench2 publish size mismatch for {src.name}")
    src.unlink(missing_ok=True)
    return dest


def publish_bench2_chunk(src: Path, chunks_dir: Path) -> Path:
    return publish_bench2_output(src, chunks_dir)


def clean_bench2_dirs(dirs: Bench2Dirs, *, touch_stage: bool = True) -> dict[str, Any]:
    """Clear merge scratch, chunks, publish; optional stage (off when sharing Bench1)."""
    stage = dirs.stage_dir if touch_stage else dirs.stage_dir
    if bench2_share_stage_with_bench1() and not touch_stage:
        clean = clean_bench_dirs(
            dirs.merge_dir,
            dirs.merge_dir,
            dirs.publish_dir,
        )
        c_removed, c_freed = _clean_tree(dirs.chunks_dir)
        clean["removed_entries"] = clean.get("removed_entries", 0) + c_removed
        clean["freed_bytes"] = clean.get("freed_bytes", 0) + c_freed
        clean["chunks_dir"] = str(dirs.chunks_dir)
        return clean
    clean = clean_bench_dirs(stage, dirs.merge_dir, dirs.publish_dir)
    c_removed, c_freed = _clean_tree(dirs.chunks_dir)
    clean["removed_entries"] = clean.get("removed_entries", 0) + c_removed
    clean["freed_bytes"] = clean.get("freed_bytes", 0) + c_freed
    clean["chunks_dir"] = str(dirs.chunks_dir)
    return clean


def _clean_tree(d: Path) -> tuple[int, int]:
    if not d.is_dir():
        return 0, 0
    removed = freed = 0
    for p in list(d.iterdir()):
        if p.is_file() or p.is_symlink():
            try:
                freed += p.stat().st_size
            except OSError:
                pass
            p.unlink(missing_ok=True)
            removed += 1
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    return removed, freed


def stop_bench2_runner(web_dir: Path, *, grace_s: float = 3.0) -> dict[str, Any]:
    web_dir = web_dir.resolve()
    pid_path = web_dir / RUN_PID
    if not pid_path.is_file():
        return {"stopped": False, "reason": "no_pid_file"}
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        pid_path.unlink(missing_ok=True)
        return {"stopped": False, "reason": "invalid_pid_file"}

    def _signal(sig: int) -> None:
        for s in (signal.SIGCONT, sig):
            try:
                os.killpg(pid, s)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, s)
                except (ProcessLookupError, OSError):
                    pass

    _signal(signal.SIGTERM)
    deadline = time.time() + grace_s
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pid_path.unlink(missing_ok=True)
            return {"stopped": True, "pid": pid, "signal": "SIGTERM"}
        time.sleep(0.15)
    _signal(signal.SIGKILL)
    pid_path.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid, "signal": "SIGKILL"}


def read_bench2_control(web_dir: Path) -> dict[str, Any]:
    path = web_dir / CONTROL_FILE
    if not path.is_file():
        return {"paused": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"paused": False}


def bench2_paused(web_dir: Path) -> bool:
    return bool(read_bench2_control(web_dir).get("paused"))


def set_bench2_paused(web_dir: Path, paused: bool) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "paused": bool(paused),
        "updated_at": time.time(),
        "updated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (web_dir / CONTROL_FILE).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def clear_bench2_control(web_dir: Path) -> None:
    set_bench2_paused(web_dir, False)


def write_status_json(web_dir: Path, payload: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    path = web_dir / "status.json"
    tmp = path.with_suffix(".json.tmp")
    payload = {**payload, "updated_at_unix": time.time()}
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _tail_text(path: Path, max_bytes: int = 4096) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if len(raw) > max_bytes:
        raw = raw[-max_bytes:]
    lines = [ln.strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def bench2_live_snapshot(web_dir: Path) -> dict[str, Any]:
    web_dir = web_dir.resolve()
    status_path = web_dir / "status.json"
    age_s: float | None = None
    phase = "idle"
    activity = ""
    updated_at: str | None = None
    status_runner_pid: int | None = None
    st: dict[str, Any] = {}
    if status_path.is_file():
        try:
            st = json.loads(status_path.read_text(encoding="utf-8"))
            phase = str(st.get("phase") or "idle")
            activity = str(st.get("activity") or "")
            updated_at = st.get("updated_at")
            if st.get("runner_pid") is not None:
                status_runner_pid = int(st["runner_pid"])
            ts = st.get("updated_at_unix")
            age_s = max(0.0, time.time() - float(ts)) if ts is not None else max(
                0.0, time.time() - status_path.stat().st_mtime
            )
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            age_s = max(0.0, time.time() - status_path.stat().st_mtime)

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False

    pid_path = web_dir / RUN_PID
    runner_pid: int | None = None
    runner_alive = False
    if pid_path.is_file():
        try:
            runner_pid = int(pid_path.read_text(encoding="utf-8").strip())
            runner_alive = _alive(runner_pid)
        except (ValueError, OSError):
            pass
    if not runner_alive and status_runner_pid is not None and _alive(status_runner_pid):
        runner_pid = status_runner_pid
        runner_alive = True
        try:
            pid_path.write_text(str(runner_pid) + "\n", encoding="utf-8")
        except OSError:
            pass

    paused = bench2_paused(web_dir)
    is_active = phase in BENCH2_ACTIVE_PHASES
    stale_limit = 45.0 if phase == "chunk_publish" else 8.0
    stale = (
        is_active
        and not paused
        and (
            not runner_alive
            or (age_s is not None and age_s > stale_limit)
            or (age_s is None and not runner_alive)
        )
    )
    status_error = st.get("error") if isinstance(st, dict) else None
    return {
        "phase": phase,
        "activity": activity,
        "updated_at": updated_at,
        "status_age_s": round(age_s, 1) if age_s is not None else None,
        "runner_pid": runner_pid,
        "runner_alive": runner_alive,
        "is_active": is_active,
        "stale": stale,
        "paused": paused,
        "error": status_error,
        "log_tail": _tail_text(web_dir / RUN_LOG),
        "server_time_unix": time.time(),
    }


def enrich_launch_config(launch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(launch)
    dirs = resolve_bench2_dirs(from_launch=merged)
    merged["stage_dir"] = str(dirs.stage_dir)
    merged["merge_dir"] = str(dirs.merge_dir)
    merged["chunks_dir"] = str(dirs.chunks_dir)
    merged["publish_dir"] = str(dirs.publish_dir)
    merged["out_dir"] = str(dirs.publish_dir)
    merged["work_dir"] = str(dirs.work_dir)
    merged.setdefault("share_stage_with_bench1", bench2_share_stage_with_bench1())
    merged.setdefault("strategy", "one-shot")
    merged.setdefault("batch_size", 10)
    merged.setdefault("final_read", "external")
    merged.setdefault("write_out", "internal")
    merged.setdefault("batch_sizes", DEFAULT_BATCH_SIZES)
    merged.setdefault("delete_staged_batches", True)
    merged.setdefault("mount", DEFAULT_MOUNT)
    merged.setdefault("camera", "Front")
    merged.setdefault("run", 1)
    merged.setdefault("limit", 30)
    merged.setdefault("skip_stage", False)
    merged.setdefault("keep_outputs", False)
    return merged


def load_launch_config(web_dir: Path) -> dict[str, Any]:
    launch_path = web_dir / LAUNCH_FILE
    if launch_path.is_file():
        try:
            data = json.loads(launch_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return enrich_launch_config(data)
        except (json.JSONDecodeError, OSError):
            pass
    return enrich_launch_config({})


def save_launch_config(web_dir: Path, launch: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    (web_dir / LAUNCH_FILE).write_text(
        json.dumps(enrich_launch_config(launch), indent=2) + "\n",
        encoding="utf-8",
    )


def normalize_strategy(value: Any) -> str:
    s = str(value or "one-shot").strip().lower()
    if s in ("one-shot", "oneshot", "one_shot"):
        return "one-shot"
    if s in ("tiered", "batch"):
        return "tiered"
    if s == "matrix":
        return "matrix"
    return "one-shot"


def normalize_final_read(value: Any) -> str:
    s = str(value or "external").strip().lower()
    return "internal" if s == "internal" else "external"


def normalize_write_out(value: Any) -> str:
    s = str(value or "internal").strip().lower()
    return "external" if s == "external" else "internal"


def update_launch_settings(
    web_dir: Path,
    *,
    strategy: str | None = None,
    batch_size: int | None = None,
    final_read: str | None = None,
    write_out: str | None = None,
    share_stage_with_bench1: bool | None = None,
    delete_staged_batches: bool | None = None,
    batch_sizes: list[int] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    launch = load_launch_config(web_dir)
    if strategy is not None:
        launch["strategy"] = normalize_strategy(strategy)
    if limit is not None:
        launch["limit"] = max(0, int(limit))
    if batch_size is not None:
        launch["batch_size"] = max(1, int(batch_size))
    if final_read is not None:
        launch["final_read"] = normalize_final_read(final_read)
    if write_out is not None:
        launch["write_out"] = normalize_write_out(write_out)
    if share_stage_with_bench1 is not None:
        launch["share_stage_with_bench1"] = bool(share_stage_with_bench1)
    if delete_staged_batches is not None:
        launch["delete_staged_batches"] = bool(delete_staged_batches)
    if batch_sizes is not None:
        launch["batch_sizes"] = [max(1, int(x)) for x in batch_sizes]
    save_launch_config(web_dir, launch)
    return launch


def spawn_bench2(launch: dict[str, Any], *, web_dir: Path) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    log_path = web_dir / RUN_LOG
    launch = enrich_launch_config(launch)
    save_launch_config(web_dir, launch)
    dirs = resolve_bench2_dirs(from_launch=launch)
    cmd = [
        sys.executable,
        str(BENCH2_SCRIPT),
        "--bench-dir",
        str(launch.get("bench_dir") or OUTPUT_BENCH2_DIR),
        "--web-dir",
        str(web_dir),
        "--mount",
        str(launch.get("mount", DEFAULT_MOUNT)),
        "--camera",
        str(launch.get("camera", "Front")),
        "--run",
        str(int(launch.get("run", 1))),
        "--strategy",
        normalize_strategy(launch.get("strategy")),
    ]
    limit = int(launch.get("limit") or 0)
    if limit > 0:
        cmd.extend(["--limit", str(limit)])
    cmd.extend(["--batch-size", str(int(launch.get("batch_size") or 10))])
    cmd.extend(["--final-read", normalize_final_read(launch.get("final_read"))])
    cmd.extend(["--write-out", normalize_write_out(launch.get("write_out"))])
    if launch.get("skip_stage"):
        cmd.append("--skip-stage")
    if launch.get("keep_outputs", True):
        cmd.append("--keep-outputs")
    else:
        cmd.append("--no-keep-outputs")
    if not launch.get("delete_staged_batches", True):
        cmd.append("--no-delete-staged")
    if launch.get("share_stage_with_bench1", bench2_share_stage_with_bench1()):
        cmd.append("--share-stage-with-bench1")
    if normalize_strategy(launch.get("strategy")) == "matrix":
        sizes = launch.get("batch_sizes") or DEFAULT_BATCH_SIZES
        cmd.append("--batch-sizes")
        cmd.append(",".join(str(int(x)) for x in sizes))
    cmd.extend(
        [
            "--stage-dir",
            str(dirs.stage_dir),
            "--merge-dir",
            str(dirs.merge_dir),
            "--chunks-dir",
            str(dirs.chunks_dir),
            "--publish-dir",
            str(dirs.publish_dir),
        ]
    )
    env = os.environ.copy()
    if under_kingston_data(dirs.publish_dir) or under_kingston_data(dirs.chunks_dir):
        env["AUTOPILOT_KINGSTON_RW"] = "1"
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n--- spawn {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    (web_dir / RUN_PID).write_text(str(proc.pid) + "\n", encoding="utf-8")
    return {"pid": proc.pid, "cmd": cmd, "log": str(log_path)}


def restart_bench2(
    *,
    web_dir: Path,
    bench_dir: Path,
    strategy: str | None = None,
    batch_size: int | None = None,
    final_read: str | None = None,
    write_out: str | None = None,
) -> dict[str, Any]:
    web_dir = web_dir.resolve()
    bench_dir = bench_dir.resolve()
    launch = load_launch_config(web_dir)
    launch["bench_dir"] = str(bench_dir)
    dirs = resolve_bench2_dirs(from_launch=launch)
    clear_bench2_control(web_dir)
    stop = stop_bench2_runner(web_dir)
    touch_stage = not bench2_share_stage_with_bench1()
    clean = clean_bench2_dirs(dirs, touch_stage=touch_stage)
    if strategy is not None:
        launch["strategy"] = normalize_strategy(strategy)
    if batch_size is not None:
        launch["batch_size"] = max(1, int(batch_size))
    if final_read is not None:
        launch["final_read"] = normalize_final_read(final_read)
    if write_out is not None:
        launch["write_out"] = normalize_write_out(write_out)
    save_launch_config(web_dir, launch)
    write_status_json(
        web_dir,
        {
            "phase": "restarting",
            "message": "очистка bench2 и новый прогон",
            "restart": {"stop": stop, "clean": clean},
        },
    )
    spawned = spawn_bench2(launch, web_dir=web_dir)
    return {"ok": True, "launch": launch, "stop": stop, "clean": clean, "spawn": spawned}


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web-dir", type=Path, default=OUTPUT_BENCH2_DIR)
    ap.add_argument("--bench-dir", type=Path, default=OUTPUT_BENCH2_DIR)
    ap.add_argument("--clean-only", action="store_true")
    ap.add_argument("--stop-only", action="store_true")
    ap.add_argument("--restart", action="store_true")
    args = ap.parse_args()

    dirs = resolve_bench2_dirs(from_launch=load_launch_config(args.web_dir))
    if args.clean_only:
        touch = not bench2_share_stage_with_bench1()
        print(json.dumps(clean_bench2_dirs(dirs, touch_stage=touch), indent=2))
        return 0
    if args.stop_only:
        print(json.dumps(stop_bench2_runner(args.web_dir), indent=2))
        return 0
    if args.restart:
        print(
            json.dumps(
                restart_bench2(web_dir=args.web_dir, bench_dir=args.bench_dir),
                indent=2,
            )
        )
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())