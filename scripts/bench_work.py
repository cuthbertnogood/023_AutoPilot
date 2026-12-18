#!/usr/bin/env python3
"""Clean bench work dirs, stop/spawn bench runner (for dashboard restart)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from kingston_volumes import guard_no_kingston_write  # noqa: E402
OUTPUT_BENCH_DIR = ROOT / "Output" / "Bench"
BENCH_SCRIPT = ROOT / "scripts" / "bench_mp4_merge_vs_ffmpeg.py"
RUN_PID = "bench_run.pid"
LAUNCH_FILE = "bench_launch.json"
RUN_LOG = "bench_run.log"
CONTROL_FILE = "bench_control.json"

DEFAULT_MOUNT = "/Volumes/NO NAME"
DEFAULT_MEDIA_VOLUME = Path("/Volumes/K-DATA-2")
DEFAULT_MEDIA_ROOT = DEFAULT_MEDIA_VOLUME / "AutoPilot"
# Off while K-DATA-2 may be repartitioned. Override still works for tests.
MEDIA_WRITES_ENABLED = False

_MEDIA_ROOT_ERR = (
    "K-DATA-2 is not mounted at {vol} — connect the Kingston XS2000 "
    "(volume K-DATA-2) before writing heavy media."
)
_MEDIA_WRITES_OFF = (
    "Writes to K-DATA-2 are turned off "
    "(MEDIA_WRITES_ENABLED in scripts/bench_work.py)."
)


def media_root() -> Path:
    """Heavy media outside the repo (staged clips, bench out, trips, dual)."""
    override = os.environ.get("AUTOPILOT_MEDIA_ROOT")
    if override:
        root = Path(override).expanduser().resolve()
        if not root.is_dir():
            print(
                f"AUTOPILOT_MEDIA_ROOT must be an existing directory: {root}",
                file=sys.stderr,
            )
            raise SystemExit(1)
        guard_no_kingston_write(root, what="AUTOPILOT_MEDIA_ROOT")
        return root

    if not MEDIA_WRITES_ENABLED:
        print(_MEDIA_WRITES_OFF, file=sys.stderr)
        raise SystemExit(1)

    if not DEFAULT_MEDIA_VOLUME.is_mount():
        print(_MEDIA_ROOT_ERR.format(vol=DEFAULT_MEDIA_VOLUME), file=sys.stderr)
        raise SystemExit(1)

    guard_no_kingston_write(DEFAULT_MEDIA_ROOT, what="media_root")
    DEFAULT_MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    return DEFAULT_MEDIA_ROOT.resolve()


def default_work_dir() -> Path:
    return (media_root() / "bench" / "work").resolve()


class ActiveTimer:
    """Elapsed time excluding user pause intervals."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()
        self._paused_at: float | None = None
        self._paused_total = 0.0

    def reset(self) -> None:
        self._t0 = time.perf_counter()
        self._paused_at = None
        self._paused_total = 0.0

    def pause(self) -> None:
        if self._paused_at is None:
            self._paused_at = time.perf_counter()

    def resume(self) -> None:
        if self._paused_at is not None:
            self._paused_total += time.perf_counter() - self._paused_at
            self._paused_at = None

    def elapsed(self) -> float:
        now = time.perf_counter()
        extra = (now - self._paused_at) if self._paused_at is not None else 0.0
        return max(0.0, now - self._t0 - self._paused_total - extra)


def read_bench_control(web_dir: Path) -> dict[str, Any]:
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


def bench_paused(web_dir: Path) -> bool:
    return bool(read_bench_control(web_dir).get("paused"))


def set_bench_paused(web_dir: Path, paused: bool) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "paused": bool(paused),
        "updated_at": time.time(),
        "updated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    path = web_dir / CONTROL_FILE
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def clear_bench_control(web_dir: Path) -> None:
    set_bench_paused(web_dir, False)


class ChildPause:
    """SIGSTOP/SIGCONT ffmpeg / mp4_merge while user pause."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._frozen = False

    def set_proc(self, proc: subprocess.Popen | None) -> None:
        self._proc = proc

    def freeze(self) -> None:
        if self._proc and self._proc.poll() is None and not self._frozen:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._frozen = True
            except (ProcessLookupError, OSError):
                pass

    def thaw(self) -> None:
        if self._proc and self._frozen:
            try:
                os.kill(self._proc.pid, signal.SIGCONT)
            except (ProcessLookupError, OSError):
                pass
            self._frozen = False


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
    text = raw.decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def bench_live_snapshot(web_dir: Path) -> dict[str, Any]:
    """Freshness + runner PID for dashboard (detect frozen status)."""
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
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                st = loaded
            phase = str(st.get("phase") or "idle")
            activity = str(st.get("activity") or "")
            updated_at = st.get("updated_at")
            if st.get("runner_pid") is not None:
                status_runner_pid = int(st["runner_pid"])
            ts = st.get("updated_at_unix")
            if ts is not None:
                age_s = max(0.0, time.time() - float(ts))
            else:
                age_s = max(0.0, time.time() - status_path.stat().st_mtime)
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            age_s = max(0.0, time.time() - status_path.stat().st_mtime)

    def _pid_alive(pid: int) -> bool:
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
            runner_alive = _pid_alive(runner_pid)
        except (ValueError, OSError):
            runner_alive = False
    # Fallback: dying runner's finally can unlink pidfile after a restart spawned a new one.
    if not runner_alive and status_runner_pid is not None and _pid_alive(status_runner_pid):
        runner_pid = status_runner_pid
        runner_alive = True
        try:
            pid_path.write_text(str(runner_pid) + "\n", encoding="utf-8")
        except OSError:
            pass

    active_phases = frozenset({"staging", "ffmpeg", "mp4_merge", "restarting"})
    is_active = phase in active_phases
    paused = bool(read_bench_control(web_dir).get("paused"))
    # Fresh status updates mean the runner is fine even if pidfile is briefly missing.
    stale = (
        is_active
        and not paused
        and (
            (age_s is not None and age_s > 8.0)
            or (age_s is None and not runner_alive)
        )
    )
    log_path = web_dir / RUN_LOG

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
        "log_tail": _tail_text(log_path) if log_path.is_file() else "",
        "server_time_unix": time.time(),
    }


def clean_work_dir(work_dir: Path) -> dict[str, Any]:
    """Remove staged clips, merge outputs, and partial files."""
    work_dir = work_dir.resolve()
    removed = 0
    freed = 0
    for sub in ("staged", "out"):
        d = work_dir / sub
        if not d.is_dir():
            continue
        for p in list(d.iterdir()):
            if p.is_file() or p.is_symlink():
                try:
                    freed += p.stat().st_size
                except OSError:
                    pass
                p.unlink(missing_ok=True)
                removed += 1
            elif p.is_dir():
                shutil_rmtree(p)
                removed += 1
    partials = list(work_dir.rglob("*.partial"))
    for p in partials:
        try:
            freed += p.stat().st_size
        except OSError:
            pass
        p.unlink(missing_ok=True)
        removed += 1
    return {
        "removed_entries": removed,
        "freed_bytes": freed,
        "work_dir": str(work_dir),
    }


def shutil_rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def stop_bench_runner(web_dir: Path, *, grace_s: float = 3.0) -> dict[str, Any]:
    pid_path = web_dir / RUN_PID
    if not pid_path.is_file():
        return {"stopped": False, "reason": "no_pid_file"}
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        pid_path.unlink(missing_ok=True)
        return {"stopped": False, "reason": "invalid_pid_file"}

    def _signal(sig: int) -> None:
        # SIGSTOP'd children (dashboard pause) ignore TERM until CONT.
        for s in (signal.SIGCONT, sig):
            try:
                os.killpg(pid, s)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, s)
                except (ProcessLookupError, OSError):
                    pass
            name = {
                signal.SIGCONT: "CONT",
                signal.SIGTERM: "TERM",
                signal.SIGKILL: "KILL",
            }.get(s, str(int(s)))
            subprocess.run(
                ["pkill", f"-{name}", "-P", str(pid)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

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


def load_launch_config(web_dir: Path) -> dict[str, Any]:
    launch_path = web_dir / LAUNCH_FILE
    if launch_path.is_file():
        try:
            data = json.loads(launch_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    status_path = web_dir / "status.json"
    if status_path.is_file():
        try:
            st = json.loads(status_path.read_text(encoding="utf-8"))
            return {
                "mount": DEFAULT_MOUNT,
                "camera": st.get("camera", "Front"),
                "run": st.get("run", 1),
                "limit": 0,
                "keep_outputs": True,
                "first": "ffmpeg",
                "restage_each": False,
            }
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "mount": DEFAULT_MOUNT,
        "camera": "Front",
        "run": 1,
        "limit": 0,
        "keep_outputs": True,
        "first": "ffmpeg",
        "restage_each": False,
    }


def save_launch_config(web_dir: Path, launch: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    (web_dir / LAUNCH_FILE).write_text(
        json.dumps(launch, indent=2) + "\n",
        encoding="utf-8",
    )


def spawn_bench(launch: dict[str, Any], *, web_dir: Path) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    log_path = web_dir / RUN_LOG
    cmd = [
        sys.executable,
        str(BENCH_SCRIPT),
        "--mount",
        str(launch.get("mount", DEFAULT_MOUNT)),
        "--camera",
        str(launch.get("camera", "Front")),
        "--run",
        str(int(launch.get("run", 1))),
    ]
    limit = int(launch.get("limit") or 0)
    if limit > 0:
        cmd.extend(["--limit", str(limit)])
    if launch.get("keep_outputs", True):
        cmd.append("--keep-outputs")
    else:
        cmd.append("--no-keep-outputs")
    first = str(launch.get("first") or "ffmpeg")
    if first not in ("ffmpeg", "mp4_merge"):
        first = "ffmpeg"
    cmd.extend(["--first", first])
    if launch.get("restage_each"):
        cmd.append("--restage-each")
    else:
        cmd.append("--no-restage-each")
    cmd.extend(
        [
            "--bench-dir",
            str(launch.get("bench_dir") or OUTPUT_BENCH_DIR),
            "--work-dir",
            str(launch.get("work_dir") or default_work_dir()),
        ]
    )
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n--- spawn {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    # Write pid immediately so dashboard doesn't race with the child's finally-unlink.
    (web_dir / RUN_PID).write_text(str(proc.pid) + "\n", encoding="utf-8")
    return {"pid": proc.pid, "cmd": cmd, "log": str(log_path)}


def normalize_first(value: Any) -> str:
    first = str(value or "ffmpeg")
    return first if first in ("ffmpeg", "mp4_merge") else "ffmpeg"


def normalize_restage_each(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def update_launch_settings(
    web_dir: Path,
    *,
    first: str | None = None,
    restage_each: bool | None = None,
) -> dict[str, Any]:
    launch = load_launch_config(web_dir)
    if first is not None:
        launch["first"] = normalize_first(first)
    if restage_each is not None:
        launch["restage_each"] = normalize_restage_each(restage_each)
    else:
        launch["restage_each"] = normalize_restage_each(launch.get("restage_each"))
    save_launch_config(web_dir, launch)
    return launch


def restart_bench(
    *,
    web_dir: Path,
    bench_dir: Path,
    work_dir: Path | None = None,
    first: str | None = None,
    restage_each: bool | None = None,
) -> dict[str, Any]:
    web_dir = web_dir.resolve()
    bench_dir = bench_dir.resolve()
    launch = load_launch_config(web_dir)
    # Clean the same path spawn will use (launch.json), not a stale default.
    if work_dir is not None:
        resolved = Path(work_dir).expanduser().resolve()
    elif launch.get("work_dir"):
        resolved = Path(str(launch["work_dir"])).expanduser().resolve()
    else:
        resolved = default_work_dir()

    clear_bench_control(web_dir)
    stop = stop_bench_runner(web_dir)
    clean = clean_work_dir(resolved)
    launch["bench_dir"] = str(bench_dir)
    launch["work_dir"] = str(resolved)
    if first is not None:
        launch["first"] = normalize_first(first)
    else:
        launch["first"] = normalize_first(launch.get("first"))
    if restage_each is not None:
        launch["restage_each"] = normalize_restage_each(restage_each)
    else:
        launch["restage_each"] = normalize_restage_each(launch.get("restage_each"))
    save_launch_config(web_dir, launch)

    write_status_json(
        web_dir,
        {
            "phase": "restarting",
            "run": launch.get("run", 1),
            "camera": launch.get("camera", "Front"),
            "message": "очистка work и новый прогон",
            "restart": {"stop": stop, "clean": clean},
        },
    )

    spawned = spawn_bench(launch, web_dir=web_dir)
    return {
        "ok": True,
        "launch": launch,
        "stop": stop,
        "clean": clean,
        "spawn": spawned,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web-dir", type=Path, default=ROOT / "Output" / "Bench")
    ap.add_argument("--bench-dir", type=Path, default=OUTPUT_BENCH_DIR)
    ap.add_argument("--work-dir", type=Path, default=None)
    ap.add_argument("--clean-only", action="store_true")
    ap.add_argument("--stop-only", action="store_true")
    ap.add_argument("--restart", action="store_true")
    args = ap.parse_args()

    work = args.work_dir or default_work_dir()
    if args.clean_only:
        print(json.dumps(clean_work_dir(work), indent=2))
        return 0
    if args.stop_only:
        print(json.dumps(stop_bench_runner(args.web_dir), indent=2))
        return 0
    if args.restart:
        print(json.dumps(restart_bench(
            web_dir=args.web_dir,
            bench_dir=args.bench_dir,
            work_dir=work,
        ), indent=2))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())