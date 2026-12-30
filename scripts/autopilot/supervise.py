"""LaunchAgents so AutoPilot web/worker survive the agent shell (exit 137)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from autopilot_paths import repo_root

WEB_LABEL = "su.ffg.autopilot.web"
WATCH_LABEL = "su.ffg.autopilot.pass-watch"
AGENTS = Path.home() / "Library" / "LaunchAgents"


def _uid_domain() -> str:
    return f"gui/{os.getuid()}"


def _template(name: str) -> Path:
    return repo_root() / "scripts" / "launchd" / name


def _load_agent(label: str, dest: Path) -> None:
    domain = _uid_domain()
    dest.parent.mkdir(parents=True, exist_ok=True)
    printed = subprocess.run(
        ["launchctl", "print", f"{domain}/{label}"],
        capture_output=True,
        text=True,
    )
    if printed.returncode == 0:
        return
    r = subprocess.run(
        ["launchctl", "bootstrap", domain, str(dest)],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0 and "already" not in (r.stderr or "").lower():
        raise RuntimeError(f"launchctl bootstrap {label}: {r.stderr}")
    subprocess.run(["launchctl", "enable", f"{domain}/{label}"], check=False, capture_output=True)


def ensure_web_agent() -> Path:
    dest = AGENTS / f"{WEB_LABEL}.plist"
    raw = _template(f"{WEB_LABEL}.plist").read_text(encoding="utf-8")
    dest.write_text(raw.replace("REPO_ROOT", str(repo_root())), encoding="utf-8")
    _load_agent(WEB_LABEL, dest)
    return dest


def ensure_watch_agent(pass_id: str) -> Path:
    dest = AGENTS / f"{WATCH_LABEL}.plist"
    py = str(repo_root() / ".venv" / "bin" / "python")
    if not Path(py).is_file():
        py = shutil.which("python3") or "/usr/bin/python3"
    raw = _template(f"{WATCH_LABEL}.plist").read_text(encoding="utf-8")
    dest.write_text(
        raw.replace("REPO_ROOT", str(repo_root()))
        .replace("PYTHON", py)
        .replace("PASS_ID", pass_id),
        encoding="utf-8",
    )
    _load_agent(WATCH_LABEL, dest)
    return dest


def bootout_watch_agent() -> None:
    subprocess.run(
        ["launchctl", "bootout", f"{_uid_domain()}/{WATCH_LABEL}"],
        check=False,
        capture_output=True,
    )


def wait_port(port: int, *, timeout_s: float = 8.0) -> bool:
    import socket

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False
