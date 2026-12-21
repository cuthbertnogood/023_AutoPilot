#!/usr/bin/env python3
"""Serve bench dashboard from Output/Bench (port 8791)."""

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
from bench_work import (  # noqa: E402
    bench_live_snapshot,
    bench_paused,
    default_work_dir,
    load_launch_config,
    normalize_first,
    normalize_restage_each,
    read_bench_control,
    restart_bench,
    set_bench_paused,
    update_launch_settings,
)

DEFAULT_BENCH_DIR = ROOT / "Output" / "Bench"
DEFAULT_WEB_DIR = ROOT / "Output" / "Bench"
DEFAULT_PORT = 8791
PID_FILE = DEFAULT_WEB_DIR / "bench_web.pid"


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
    """Kill previous bench_web from pidfile and anything listening on the port."""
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

    def _still_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not any(_still_alive(p) for p in killed) and not _pids_listening(port):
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
    """Start bench_web in background; optionally kill the previous instance first."""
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
    with log_path.open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--port", str(port)],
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
    else:
        print(f"warn: bench web did not start (see {log_path})", file=sys.stderr)
    if open_browser and server_alive(port):
        subprocess.run(
            ["open", f"http://127.0.0.1:{port}/bench.html"],
            check=False,
        )


def make_handler(web_dir: Path) -> type[SimpleHTTPRequestHandler]:
    """Python 3.14 needs directory via __init__, not a class attribute on type()."""

    root = str(web_dir.resolve())

    bench_dir = str(DEFAULT_BENCH_DIR.resolve())

    class BenchHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, directory=root, **kwargs)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/api/bench/live":
                snap = bench_live_snapshot(Path(root))
                data = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/bench/control":
                ctrl = read_bench_control(Path(root))
                data = json.dumps(ctrl, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/bench/launch":
                launch = load_launch_config(Path(root))
                launch["first"] = normalize_first(launch.get("first"))
                launch["restage_each"] = normalize_restage_each(launch.get("restage_each"))
                data = json.dumps(launch, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            super().do_GET()

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/api/bench/settings":
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    body = {}
                launch = update_launch_settings(
                    Path(root),
                    first=body.get("first"),
                    restage_each=(
                        body["restage_each"] if "restage_each" in body else None
                    ),
                )
                data = json.dumps({"ok": True, "launch": launch}, ensure_ascii=False).encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/bench/pause":
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    body = {}
                web = Path(root)
                if "paused" in body:
                    paused = bool(body["paused"])
                else:
                    paused = not bench_paused(web)
                result = set_bench_paused(web, paused)
                data = json.dumps({"ok": True, **result}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if path != "/api/bench/restart":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                body = {}
            work_dir_raw = body.get("work_dir")
            work_dir = Path(work_dir_raw) if work_dir_raw else None
            try:
                result = restart_bench(
                    web_dir=Path(root),
                    bench_dir=Path(body.get("bench_dir") or bench_dir),
                    work_dir=work_dir,
                    first=body.get("first"),
                    restage_each=(
                        body["restage_each"] if "restage_each" in body else None
                    ),
                )
                data = json.dumps(result, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:  # noqa: BLE001
                err = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)

        def end_headers(self) -> None:
            if self.path.endswith((".html", ".json")):
                self.send_header("Cache-Control", "no-store, must-revalidate")
            super().end_headers()

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(
                "%s - - [%s] %s\n"
                % (self.address_string(), self.log_date_time_string(), fmt % args)
            )

    return BenchHandler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--web-dir",
        type=Path,
        default=DEFAULT_WEB_DIR,
        help="directory to serve",
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--open", action="store_true", help="open bench.html in browser")
    ap.add_argument(
        "--ensure",
        action="store_true",
        help="exit 0 after starting background server if needed",
    )
    ap.add_argument(
        "--restart",
        action="store_true",
        help="kill old bench_web (pidfile/port) then start a fresh background server",
    )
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
    if not (web_dir / "bench.html").is_file():
        print(f"warn: missing {web_dir / 'bench.html'}", file=sys.stderr)

    url = f"http://127.0.0.1:{args.port}/bench.html"
    handler = make_handler(web_dir)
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