#!/usr/bin/env python3
"""AutoPilot web panel (port 8794)."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

from autopilot.runner import (  # noqa: E402
    PassRunnerError,
    check_environment,
    pass_dir_for,
    prepare_plan,
    request_stop,
    spawn_worker,
)
from autopilot.planner import load_manifest, manifest_from_dict  # noqa: E402
from autopilot.io_util import read_json  # noqa: E402
from autopilot_paths import autopilot_web_port, configured_passes_dir  # noqa: E402

STATIC = SCRIPTS / "static"
OUTPUT = ROOT / "Output" / "AutoPilot"
DEFAULT_PORT = autopilot_web_port()
TOKEN_FILE = OUTPUT / "web_token.txt"
PID_FILE = OUTPUT / "autopilot_web.pid"


def _latest_pass_dir() -> Path | None:
    root = configured_passes_dir()
    if not root.is_dir():
        return None
    manifests = sorted(root.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime)
    return manifests[-1].parent if manifests else None


def _load_pass_view(pass_dir: Path):
    status_path = pass_dir / "status.json"
    if status_path.is_file():
        return manifest_from_dict(read_json(status_path))
    return load_manifest(pass_dir)


def _snapshot() -> dict[str, Any]:
    env = check_environment()
    pass_dir = _latest_pass_dir()
    manifest = None
    worker: dict[str, Any] = {}
    if pass_dir and (pass_dir / "manifest.json").is_file():
        if (pass_dir / "status.json").is_file():
            raw = read_json(pass_dir / "status.json")
            worker = dict(raw.get("worker") or {})
            manifest = manifest_from_dict(raw)
        else:
            manifest = load_manifest(pass_dir)
    return {
        "env": env,
        "pass_id": manifest.pass_id if manifest else None,
        "phase": manifest.phase if manifest else None,
        "worker": worker,
        "publications": [
            {
                "index": p.index,
                "mode": p.mode,
                "title": p.title,
                "duration_s": p.duration_s,
                "upload_status": p.upload_status,
                "video_id": p.video_id,
                "segments_total": len(p.segments),
                "segments_done": sum(1 for s in p.segments if s.status == "done"),
            }
            for p in (manifest.publications if manifest else [])
        ],
        "bad_clips": manifest.bad_clips if manifest else [],
        "ts": time.time(),
    }


def _load_token() -> str:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.is_file():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    tok = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(tok, encoding="utf-8")
    TOKEN_FILE.chmod(0o600)
    return tok


class Handler(SimpleHTTPRequestHandler):
    api_token = ""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def _ok_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        if not origin:
            return True
        return origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")

    def _authorized(self) -> bool:
        auth = self.headers.get("X-Autopilot-Token", "")
        return secrets.compare_digest(auth, self.api_token)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/status":
            self._json(_snapshot())
            return
        if path == "/autopilot.html" or path == "/":
            self.path = "/autopilot.html"
            return super().do_GET()
        return super().do_GET()

    def do_POST(self) -> None:
        if not self._ok_origin() or not self._authorized():
            self._json({"error": "forbidden — open panel with token from startup URL"}, status=403)
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            data = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            self.send_error(400)
            return
        if path == "/api/plan":
            try:
                manifest = prepare_plan(
                    pass_id=data.get("pass_id"),
                    profile=data.get("profile") or "quality",
                    privacy=data.get("privacy") or "private",
                    skip_disk_check=bool(data.get("skip_disk_check")),
                )
                self._json({"pass_id": manifest.pass_id, "publications": len(manifest.publications)})
            except Exception as exc:
                self._json({"error": str(exc)}, status=400)
            return
        if path == "/api/run":
            pass_id = data.get("pass_id")
            if not pass_id:
                pd = _latest_pass_dir()
                pass_id = pd.name if pd else None
            if not pass_id:
                self._json({"error": "no pass"}, status=400)
                return
            try:
                pid = spawn_worker(pass_id)
            except PassRunnerError as exc:
                self._json({"error": str(exc)}, status=400)
                return
            self._json({"pid": pid, "pass_id": pass_id})
            return
        if path == "/api/stop":
            pass_id = data.get("pass_id")
            if not pass_id:
                pd = _latest_pass_dir()
                pass_id = pd.name if pd else None
            if not pass_id:
                self._json({"error": "no pass"}, status=400)
                return
            request_stop(pass_dir_for(pass_id))
            self._json({"ok": True, "pass_id": pass_id})
            return
        self.send_error(404)

    def _json(self, obj: Any, status: int = 200) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: Any) -> None:
        if args and str(args[0]).startswith("GET /api"):
            return
        super().log_message(fmt, *args)


def _clear_stale_web_pid() -> None:
    if not PID_FILE.is_file():
        return
    try:
        old = int(PID_FILE.read_text(encoding="utf-8").strip())
        os.kill(old, 0)
    except (ProcessLookupError, ValueError):
        PID_FILE.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--restart", action="store_true", help="Clear stale pidfile before bind")
    args = ap.parse_args(argv)
    if args.restart:
        _clear_stale_web_pid()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    token = _load_token()
    Handler.api_token = token
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    url = f"http://127.0.0.1:{args.port}/autopilot.html#{token}"
    print(url)
    if args.open:
        webbrowser.open(url.split("#")[0] + f"?token={token}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        PID_FILE.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())