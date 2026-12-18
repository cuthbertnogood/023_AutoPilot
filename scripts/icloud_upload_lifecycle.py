"""Spawn and control the iCloud upload OS worker."""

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
DEFAULT_STATE_DIR = ROOT / "Output" / "iCloudOffload"
UPLOAD_PID_NAME = "icloud_upload.pid"
UPLOAD_CONTROL_NAME = "upload_control.json"
UPLOAD_STATUS_NAME = "upload_status.json"
UPLOAD_LOG_NAME = "icloud_upload.log"
WORKER_SCRIPT = ROOT / "scripts" / "icloud_upload_worker.py"


def _upload_paths(state_dir: Path) -> tuple[Path, Path, Path, Path]:
    state_dir = state_dir.resolve()
    return (
        state_dir / UPLOAD_PID_NAME,
        state_dir / UPLOAD_CONTROL_NAME,
        state_dir / UPLOAD_STATUS_NAME,
        state_dir / UPLOAD_LOG_NAME,
    )


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _child_pids(pid: int) -> list[int]:
    try:
        out = subprocess.check_output(
            ["pgrep", "-P", str(pid)],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return []
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pids.append(int(line))
        except ValueError:
            continue
    return pids


def _collect_tree(pid: int, seen: set[int] | None = None) -> list[int]:
    if seen is None:
        seen = set()
    if pid <= 0 or pid == os.getpid() or pid in seen:
        return []
    seen.add(pid)
    found: list[int] = []
    for child in _child_pids(pid):
        found.extend(_collect_tree(child, seen))
    found.append(pid)
    return found


def terminate_process_tree(pid: int, *, wait_s: float = 3.0) -> None:
    tree = _collect_tree(pid)
    if not tree:
        return
    for item in tree:
        try:
            os.kill(item, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if not any(_alive(item) for item in tree):
            return
        time.sleep(0.1)
    for item in _collect_tree(pid):
        try:
            os.kill(item, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def read_upload_control(state_dir: Path) -> dict[str, Any]:
    _, control_path, _, _ = _upload_paths(state_dir)
    if not control_path.is_file():
        return {"paused": False, "stop": False}
    try:
        data = json.loads(control_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"paused": False, "stop": False}
    if not isinstance(data, dict):
        return {"paused": False, "stop": False}
    return {
        "paused": bool(data.get("paused")),
        "stop": bool(data.get("stop")),
        "hold_large_quarantine": bool(data.get("hold_large_quarantine")),
    }


def write_upload_control(
    state_dir: Path,
    *,
    paused: bool | None = None,
    stop: bool | None = None,
    hold_large_quarantine: bool | None = None,
) -> dict[str, Any]:
    _, control_path, _, _ = _upload_paths(state_dir)
    cur = read_upload_control(state_dir)
    if paused is not None:
        cur["paused"] = bool(paused)
    if stop is not None:
        cur["stop"] = bool(stop)
    if hold_large_quarantine is not None:
        cur["hold_large_quarantine"] = bool(hold_large_quarantine)
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = control_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(control_path)
    return cur


def read_upload_status_file(state_dir: Path) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "scripts"))
    from icloud_offload_work import load_status_file  # noqa: PLC0415

    _, _, status_path, _ = _upload_paths(state_dir)
    return load_status_file(status_path)


def upload_worker_pid(state_dir: Path) -> int | None:
    pid_path, _, _, _ = _upload_paths(state_dir)
    if not pid_path.is_file():
        return None
    try:
        return int(pid_path.read_text(encoding="utf-8").strip().splitlines()[0])
    except (ValueError, OSError):
        return None


def upload_worker_alive(state_dir: Path) -> bool:
    pid = upload_worker_pid(state_dir)
    return pid is not None and _alive(pid)


def should_ensure_upload_worker(state_dir: Path) -> bool:
    if upload_worker_alive(state_dir):
        return False
    sys.path.insert(0, str(ROOT / "scripts"))
    from icloud_offload_work import (  # noqa: PLC0415
        DEFAULT_BACKUP_ROOT,
        collect_material_upload_paths,
        copy_job_active,
        load_manifest,
        load_status_file,
    )

    state_dir = state_dir.resolve()
    copy_st = load_status_file(state_dir / "status.json")
    if copy_job_active(copy_st):
        return True
    manifest = load_manifest(state_dir / "manifest.jsonl")
    paths = collect_material_upload_paths(DEFAULT_BACKUP_ROOT, manifest)
    return len(paths) > 0


def ensure_upload_worker(
    state_dir: Path,
    *,
    backup_root: Path | None = None,
) -> dict[str, Any]:
    state_dir = state_dir.resolve()
    if upload_worker_alive(state_dir):
        return {"ok": True, "running": True, "pid": upload_worker_pid(state_dir)}
    write_upload_control(state_dir, stop=False)
    pid_path, _, _, log_path = _upload_paths(state_dir)
    cmd = [
        sys.executable,
        "-u",
        str(WORKER_SCRIPT),
        "--state-dir",
        str(state_dir),
    ]
    if backup_root:
        cmd.extend(["--backup-root", str(backup_root)])
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("a", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    log_file.close()
    pid_path.write_text(str(proc.pid) + "\n", encoding="utf-8")
    return {"ok": True, "running": True, "pid": proc.pid, "started": True}


def stop_upload_worker(state_dir: Path) -> None:
    write_upload_control(state_dir, stop=True, paused=False)
    pid = upload_worker_pid(state_dir)
    pid_path, _, _, _ = _upload_paths(state_dir)
    if pid:
        terminate_process_tree(pid)
    pid_path.unlink(missing_ok=True)