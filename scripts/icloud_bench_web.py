#!/usr/bin/env python3
"""Serve iCloud upload bench dashboard from Output/iCloudBench (port 8793)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from icloud_offload_work import DEFAULT_STATE_DIR  # noqa: E402
from icloud_upload_lifecycle import read_upload_status_file  # noqa: E402

DEFAULT_WEB_DIR = ROOT / "Output" / "iCloudBench"
DEFAULT_PORT = 8793


def server_alive(port: int = DEFAULT_PORT) -> bool:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/bench.html", timeout=1.5
        ) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _pids_listening(port: int) -> list[int]:
    try:
        out = subprocess.check_output(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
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


def _kill_pid(pid: int, *, sig: int = signal.SIGTERM) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


def stop_server(
    web_dir: Path | None = None,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    web_dir = (web_dir or DEFAULT_WEB_DIR).resolve()
    pid_path = web_dir / "bench_web.pid"
    killed: list[int] = []

    if pid_path.is_file():
        try:
            old = int(pid_path.read_text(encoding="utf-8").strip().splitlines()[0])
        except (ValueError, OSError):
            old = None
        if old is not None and _kill_pid(old):
            killed.append(old)

    for pid in _pids_listening(port):
        if pid not in killed and _kill_pid(pid):
            killed.append(pid)

    deadline = time.time() + 3.0
    while time.time() < deadline:
        alive = False
        for pid in killed:
            try:
                os.kill(pid, 0)
                alive = True
            except ProcessLookupError:
                pass
            except PermissionError:
                alive = True
        if not alive and not _pids_listening(port):
            break
        time.sleep(0.1)
    else:
        for pid in set(killed) | set(_pids_listening(port)):
            _kill_pid(pid, sig=signal.SIGKILL)

    pid_path.unlink(missing_ok=True)
    return {"stopped": sorted(set(killed)), "port": port}


def ensure_server(
    web_dir: Path | None = None,
    port: int = DEFAULT_PORT,
    *,
    open_browser: bool = False,
    force_restart: bool = False,
) -> None:
    web_dir = (web_dir or DEFAULT_WEB_DIR).resolve()
    web_dir.mkdir(parents=True, exist_ok=True)
    pid_path = web_dir / "bench_web.pid"

    if force_restart:
        stop_server(web_dir, port)
    elif server_alive(port):
        if open_browser:
            subprocess.run(
                ["open", f"http://127.0.0.1:{port}/bench.html"],
                check=False,
            )
        return

    log_path = web_dir / "bench_web.log"
    script = Path(__file__).resolve()
    with log_path.open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(script), "--web-dir", str(web_dir), "--port", str(port)],
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    pid_path.write_text(str(proc.pid) + "\n", encoding="utf-8")
    for _ in range(40):
        if server_alive(port):
            break
        time.sleep(0.1)
    if open_browser and server_alive(port):
        subprocess.run(
            ["open", f"http://127.0.0.1:{port}/bench.html"],
            check=False,
        )


def make_handler(web_dir: Path, state_dir: Path) -> type[SimpleHTTPRequestHandler]:
    root = str(web_dir.resolve())
    sd = state_dir.resolve()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, directory=root, **kwargs)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/api/upload/status":
                try:
                    snap = read_upload_status_file(sd)
                except Exception as exc:  # noqa: BLE001
                    snap = {"error": str(exc)}
                data = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            super().do_GET()

        def end_headers(self) -> None:
            if self.path.endswith((".html", ".json")):
                self.send_header("Cache-Control", "no-store, must-revalidate")
            super().end_headers()

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(
                "%s - - [%s] %s\n"
                % (self.address_string(), self.log_date_time_string(), fmt % args)
            )

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web-dir", type=Path, default=DEFAULT_WEB_DIR)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--ensure", action="store_true")
    ap.add_argument("--restart", action="store_true")
    args = ap.parse_args()

    if args.ensure or args.restart:
        ensure_server(
            args.web_dir,
            args.port,
            open_browser=args.open,
            force_restart=bool(args.restart),
        )
        return 0

    web_dir = args.web_dir.resolve()
    web_dir.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{args.port}/bench.html"
    handler = make_handler(web_dir, args.state_dir)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    print(f"serving {web_dir} at {url}", file=sys.stderr)
    if args.open:
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())