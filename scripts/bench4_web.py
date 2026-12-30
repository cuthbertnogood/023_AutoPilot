#!/usr/bin/env python3
"""Serve Bench4 dashboard from Output/Bench4 (port 8795)."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from bench4_work import DEFAULT_PORT, OUTPUT_BENCH4_DIR  # noqa: E402

PAGE = "bench4.html"


def server_alive(port: int = DEFAULT_PORT) -> bool:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{PAGE}", timeout=1.5) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def stop_server(port: int = DEFAULT_PORT) -> None:
    pid_path = OUTPUT_BENCH4_DIR / "bench4_web.pid"
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text().strip().splitlines()[0])
            os.kill(pid, signal.SIGTERM)
        except (ValueError, ProcessLookupError, OSError):
            pass
        pid_path.unlink(missing_ok=True)
    try:
        out = subprocess.check_output(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            try:
                os.kill(int(line.strip()), signal.SIGTERM)
            except (ValueError, ProcessLookupError, OSError):
                continue
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pass


def make_handler(web_dir: Path) -> type[SimpleHTTPRequestHandler]:
    class Bench4Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(web_dir), **kwargs)

    return Bench4Handler


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--ensure", action="store_true")
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()
    OUTPUT_BENCH4_DIR.mkdir(parents=True, exist_ok=True)
    if args.restart:
        stop_server(args.port)
    if args.ensure and server_alive(args.port):
        if args.open:
            subprocess.run(["open", f"http://127.0.0.1:{args.port}/{PAGE}"], check=False)
        return 0
    stop_server(args.port)
    log_path = OUTPUT_BENCH4_DIR / "bench4_web.log"
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(OUTPUT_BENCH4_DIR))
    pid_path = OUTPUT_BENCH4_DIR / "bench4_web.pid"
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    if args.open:
        subprocess.Popen(["open", f"http://127.0.0.1:{args.port}/{PAGE}"])
    try:
        with log_path.open("a", encoding="utf-8") as logf:
            logf.write(f"bench4_web listening :{args.port}\n")
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        pid_path.unlink(missing_ok=True)
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())