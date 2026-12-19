#!/usr/bin/env python3
"""Web UI for K-DATA / K-DATA-2 → iCloud Drive/BACKUP offload."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from icloud_offload_work import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    DEFAULT_STATE_DIR,
    OffloadController,
    build_upload_failures_payload,
    build_yandex_anchors_payload,
)
from json_utf8 import dumps as json_dumps  # noqa: E402
from icloud_upload_lifecycle import (  # noqa: E402
    ensure_upload_worker,
    read_upload_status_file,
    should_ensure_upload_worker,
    stop_upload_worker,
    upload_worker_alive,
    upload_worker_pid,
    write_upload_control,
)
from kingston_volumes import kingston_readonly_startup  # noqa: E402

DEFAULT_WEB_DIR = DEFAULT_STATE_DIR
DEFAULT_PORT = 8792

_CONTROLLER: OffloadController | None = None


class ReuseHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def get_controller(
    state_dir: Path | None = None,
    backup_root: Path | None = None,
) -> OffloadController:
    global _CONTROLLER
    if _CONTROLLER is None:
        _CONTROLLER = OffloadController(state_dir, backup_root)
    return _CONTROLLER


def server_alive(port: int = DEFAULT_PORT) -> bool:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/", timeout=1.5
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
    """Descendants first, then pid. Skips this process."""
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


def terminate_process_tree(pid: int, *, wait_s: float = 3.0) -> None:
    """SIGTERM the process and its children, then SIGKILL whatever is left."""
    tree = _collect_tree(pid)
    if not tree:
        return
    for item in tree:
        _kill_pid(item, sig=signal.SIGTERM)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if not any(_alive(item) for item in tree):
            return
        time.sleep(0.1)
    leftovers = _collect_tree(pid)
    seen = set(leftovers)
    for item in tree:
        if item not in seen:
            leftovers.append(item)
    for item in leftovers:
        _kill_pid(item, sig=signal.SIGKILL)


def _pgrep_f(pattern: str) -> list[int]:
    try:
        out = subprocess.check_output(
            ["pgrep", "-f", pattern],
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


def kill_stale_offload(web_dir: Path | None = None, port: int = DEFAULT_PORT) -> None:
    """Stop prior server, upload worker, and stray offload script processes."""
    web_dir = (web_dir or DEFAULT_WEB_DIR).resolve()
    me = os.getpid()
    pid_path = web_dir / "icloud_offload.pid"
    roots: set[int] = set()
    if pid_path.is_file():
        try:
            roots.add(int(pid_path.read_text(encoding="utf-8").strip().splitlines()[0]))
        except (ValueError, OSError):
            pass
    worker_pid = upload_worker_pid(web_dir)
    if worker_pid:
        roots.add(worker_pid)
    for pid in _pids_listening(port):
        roots.add(pid)
    script_markers = (
        str(ROOT / "scripts" / "icloud_offload.py"),
        str(ROOT / "scripts" / "icloud_upload_worker.py"),
    )
    for marker in script_markers:
        for pid in _pgrep_f(marker):
            if pid != me:
                roots.add(pid)
    write_upload_control(web_dir, stop=True, paused=False)
    for root in sorted(roots):
        if root != me:
            terminate_process_tree(root)
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not _pids_listening(port) and not any(
            _alive(pid) for pid in roots if pid != me
        ):
            break
        time.sleep(0.1)
    else:
        for pid in _pids_listening(port):
            terminate_process_tree(pid)
        for root in roots:
            if root != me and _alive(root):
                terminate_process_tree(root)
    pid_path.unlink(missing_ok=True)
    stop_upload_worker(web_dir)


def stop_server(web_dir: Path | None = None, port: int = DEFAULT_PORT) -> None:
    kill_stale_offload(web_dir, port)


def make_handler(
    web_dir: Path,
    controller: OffloadController,
) -> type[SimpleHTTPRequestHandler]:
    root = str(web_dir.resolve())

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, directory=root, **kwargs)

        def _json_response(self, code: int, payload: dict[str, Any]) -> None:
            data = json_dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                return json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/api/status":
                self._json_response(200, controller.read_status())
                return
            if path == "/api/upload/status":
                st = read_upload_status_file(web_dir)
                if not st:
                    st = {
                        "phase": "idle",
                        "message": "воркер заливки не запущен",
                        "running": upload_worker_alive(web_dir),
                    }
                else:
                    st = dict(st)
                    st["running"] = upload_worker_alive(web_dir)
                self._json_response(200, st)
                return
            if path == "/api/upload/failures":
                self._json_response(
                    200,
                    build_upload_failures_payload(web_dir, controller.backup_root),
                )
                return
            if path == "/api/yandex/anchors":
                self._json_response(200, build_yandex_anchors_payload(web_dir))
                return
            if path == "/api/map":
                self._json_response(200, controller.file_map())
                return
            if path == "/":
                self.path = "/index.html"
            super().do_GET()

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/api/start":
                self._json_response(200, controller.start_copy())
                return
            if path == "/api/auto":
                body = self._read_json_body()
                self._json_response(200, controller.set_auto_copy(bool(body.get("enabled", True))))
                return
            if path == "/api/pause":
                body = self._read_json_body()
                paused = bool(body.get("paused", True))
                if "toggle" in body and body["toggle"]:
                    st = controller.read_status()
                    paused = not st.get("paused", False)
                self._json_response(200, controller.set_paused(paused))
                return
            if path == "/api/stop":
                self._json_response(200, controller.request_stop())
                return
            if path == "/api/upload/start":
                write_upload_control(web_dir, paused=False, stop=False)
                self._json_response(
                    200,
                    ensure_upload_worker(web_dir, backup_root=controller.backup_root),
                )
                return
            if path == "/api/upload/pause":
                body = self._read_json_body()
                paused = bool(body.get("paused", True))
                if "toggle" in body and body["toggle"]:
                    paused = not read_upload_status_file(web_dir).get("paused", False)
                if not paused and not upload_worker_alive(web_dir):
                    ensure_upload_worker(web_dir, backup_root=controller.backup_root)
                write_upload_control(web_dir, paused=paused, stop=False)
                self._json_response(200, {"ok": True, "paused": paused})
                return
            if path == "/api/upload/stop":
                stop_upload_worker(web_dir)
                self._json_response(200, {"ok": True})
                return
            if path == "/api/scan":
                controller.request_scan()
                self._json_response(200, {"ok": True})
                return
            if path == "/api/cleanup":
                body = self._read_json_body()
                self._json_response(
                    200, controller.set_cleanup(bool(body.get("open", True)))
                )
                return
            self.send_error(404)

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


def serve_foreground(
    web_dir: Path,
    port: int,
    *,
    backup_root: Path | None = None,
    open_browser: bool = False,
    ro_ok: bool | None = None,
) -> int:
    """HTTP UI in this process; children die when this process exits."""
    kill_stale_offload(web_dir, port)
    web_dir = web_dir.resolve()
    web_dir.mkdir(parents=True, exist_ok=True)
    pid_path = web_dir / "icloud_offload.pid"
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    if ro_ok is None:
        ro_ok = kingston_readonly_startup()

    ctrl = get_controller(web_dir, backup_root)

    url = f"http://127.0.0.1:{port}/"
    handler = make_handler(web_dir, ctrl)
    server = ReuseHTTPServer(("127.0.0.1", port), handler)

    def _request_stop(signum: int, _frame: object) -> None:
        print(
            f"\nостановка ({signal.Signals(signum).name})…",
            file=sys.stderr,
            flush=True,
        )
        server.shutdown()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGHUP, _request_stop)

    print(f"icloud offload UI at {url}", file=sys.stderr, flush=True)
    print(f"destination {ctrl.backup_root}", file=sys.stderr, flush=True)
    print("Сервер в этом терминале. Ctrl+C останавливает выгрузку.", file=sys.stderr, flush=True)
    ctrl.log(
        "Kingston: Spotlight выключен, тома read-only"
        if ro_ok
        else "Kingston: Spotlight или read-only не на всех томах — см. консоль/лог",
        flush_status=False,
    )
    ctrl.log(f"сервер слушает {url}", flush_status=False)

    def _post_listen_boot() -> None:
        ctrl.request_wait_for_ssd()
        if should_ensure_upload_worker(web_dir):
            ensure_upload_worker(web_dir, backup_root=ctrl.backup_root)

    threading.Thread(
        target=_post_listen_boot, name="offload-boot", daemon=True
    ).start()

    if open_browser:
        subprocess.Popen(
            ["open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    finally:
        stop_upload_worker(web_dir)
        for child in _child_pids(os.getpid()):
            terminate_process_tree(child)
        server.server_close()
        try:
            cur = pid_path.read_text(encoding="utf-8").strip().splitlines()[0]
            if cur == str(os.getpid()):
                pid_path.unlink(missing_ok=True)
        except (OSError, IndexError):
            pid_path.unlink(missing_ok=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web-dir", type=Path, default=DEFAULT_WEB_DIR)
    ap.add_argument(
        "--backup-root",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help="iCloud BACKUP folder (default: CloudDocs/BACKUP)",
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--ensure", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument(
        "--stop",
        action="store_true",
        help="stop server, upload worker, and stray offload processes",
    )
    args = ap.parse_args()

    if args.stop:
        stop_server(args.web_dir, args.port)
        print("icloud offload web stopped", file=sys.stderr)
        return 0

    ro_ok = kingston_readonly_startup()
    return serve_foreground(
        args.web_dir,
        args.port,
        backup_root=args.backup_root,
        open_browser=args.open,
        ro_ok=ro_ok,
    )


if __name__ == "__main__":
    raise SystemExit(main())