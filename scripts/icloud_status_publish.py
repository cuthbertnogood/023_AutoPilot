"""Publish redacted offload snapshot to private git repo (ICLOUD_STATUS_REPO)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from json_utf8 import dumps as json_dumps

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE_DIR = ROOT / "Output" / "iCloudOffload"
MAP_VIEWER_SRC = ROOT / "scripts" / "static" / "icloud_offload_map.html"
MAP_INDEX_SRC = ROOT / "scripts" / "static" / "icloud_offload_status_index.html"
DEFAULT_REPO = Path(
    os.environ.get(
        "ICLOUD_STATUS_REPO",
        Path.home() / "work" / "cursor" / "icloud-offload-status",
    )
)
PUBLISH_INTERVAL_SEC = 300.0
GIT_TIMEOUT_SEC = 120.0

_PATHISH = re.compile(r"[/\\]")


def _strip_pathish(text: str) -> str:
    if not text or _PATHISH.search(text):
        return ""
    return text


def _redact_pipeline(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": raw.get("phase"),
        "message": _strip_pathish(str(raw.get("message") or "")),
        "paused": raw.get("paused"),
        "scan": _redact_scan(raw.get("scan")),
        "progress": dict(raw.get("progress") or {}),
        "rate": dict(raw.get("rate") or {}),
        "forecast": deepcopy(raw.get("forecast") or {}),
        "destination": deepcopy(raw.get("destination") or {}),
        "batch": dict(raw.get("batch") or {}),
        "ready_for_copy": raw.get("ready_for_copy"),
        "auto_copy": raw.get("auto_copy"),
        "failed": _redact_failed(raw.get("failed")),
        "cleanup": raw.get("cleanup"),
        "upload": deepcopy(raw.get("upload") or {}),
        "updated_at": raw.get("updated_at"),
    }


def _redact_upload_pipeline(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": raw.get("phase"),
        "message": _strip_pathish(str(raw.get("message") or "")),
        "paused": raw.get("paused"),
        "copy_job_active": raw.get("copy_job_active"),
        "progress": dict(raw.get("progress") or {}),
        "forecast": deepcopy(raw.get("forecast") or {}),
        "destination": deepcopy(raw.get("destination") or {}),
        "upload": deepcopy(raw.get("upload") or {}),
        "updated_at": raw.get("updated_at"),
    }


def _combined_phase(copy_raw: dict[str, Any], upload_raw: dict[str, Any]) -> str:
    cp = str(copy_raw.get("phase") or "idle")
    up = str(upload_raw.get("phase") or "idle")
    if cp in ("copying", "scanning", "waiting_ssd", "cleanup", "reconnecting"):
        return cp
    if cp == "paused":
        return "paused"
    if up and up not in ("idle", "done"):
        return up
    if cp in ("done", "stopped", "error"):
        return cp
    return up or cp


def build_publish_snapshot(
    copy_raw: dict[str, Any],
    upload_raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    upload_raw = upload_raw or {}
    return redact_status({"copy": copy_raw, "upload": upload_raw})


def redact_status(raw: dict[str, Any]) -> dict[str, Any]:
    """Snapshot for git: metrics only, no file names or absolute paths."""
    if "copy" in raw:
        copy_part = raw.get("copy") or {}
        upload_part = raw.get("upload") or {}
        return {
            "phase": _combined_phase(copy_part, upload_part),
            "message": _strip_pathish(
                str(copy_part.get("message") or upload_part.get("message") or "")
            ),
            "copy": _redact_pipeline(copy_part if isinstance(copy_part, dict) else {}),
            "upload": _redact_upload_pipeline(
                upload_part if isinstance(upload_part, dict) else {}
            ),
            "disk_free_bytes": copy_part.get("disk_free_bytes")
            or upload_part.get("disk_free_bytes"),
            "volumes": _redact_volumes(copy_part.get("volumes")),
            "icloud": _redact_icloud(
                copy_part.get("icloud") or upload_part.get("icloud")
            ),
            "updated_at": copy_part.get("updated_at")
            or upload_part.get("updated_at"),
        }
    out: dict[str, Any] = {
        "phase": raw.get("phase"),
        "message": _strip_pathish(str(raw.get("message") or "")),
        "paused": raw.get("paused"),
        "scan": _redact_scan(raw.get("scan")),
        "progress": dict(raw.get("progress") or {}),
        "rate": dict(raw.get("rate") or {}),
        "forecast": deepcopy(raw.get("forecast") or {}),
        "destination": deepcopy(raw.get("destination") or {}),
        "batch": dict(raw.get("batch") or {}),
        "disk_free_bytes": raw.get("disk_free_bytes"),
        "volumes": _redact_volumes(raw.get("volumes")),
        "icloud": _redact_icloud(raw.get("icloud")),
        "ready_for_copy": raw.get("ready_for_copy"),
        "auto_copy": raw.get("auto_copy"),
        "failed": _redact_failed(raw.get("failed")),
        "cleanup": raw.get("cleanup"),
        "updated_at": raw.get("updated_at"),
    }
    return out


def _redact_scan(scan: Any) -> dict[str, Any]:
    if not isinstance(scan, dict):
        return {}
    payload = dict(scan)
    live = payload.get("live")
    if isinstance(live, dict):
        clean = {k: v for k, v in live.items() if k != "dir"}
        payload["live"] = clean
    return payload


def _redact_volumes(volumes: Any) -> dict[str, Any]:
    if not isinstance(volumes, dict):
        return {}
    out: dict[str, Any] = {}
    for name, info in volumes.items():
        if not isinstance(info, dict):
            continue
        out[name] = {
            "exists": info.get("exists"),
            "mounted": info.get("mounted"),
            "read_only": info.get("read_only"),
        }
    return out


def _redact_icloud(icloud: Any) -> dict[str, Any]:
    if not isinstance(icloud, dict):
        return {}
    detail = _strip_pathish(str(icloud.get("detail") or ""))
    return {
        "ok": icloud.get("ok"),
        "detail": detail,
        "checked_at": icloud.get("checked_at"),
        "queue_files": icloud.get("queue_files"),
        "queue_bytes": icloud.get("queue_bytes"),
        "logical_bytes": icloud.get("logical_bytes"),
        "local_bytes": icloud.get("local_bytes"),
    }


def _redact_failed(failed: Any) -> dict[str, Any]:
    if not isinstance(failed, dict):
        return {"files": 0, "bytes": 0}
    return {
        "files": failed.get("files", 0),
        "bytes": failed.get("bytes", 0),
    }


def _fingerprint(snapshot: dict[str, Any]) -> str:
    skip = {"updated_at"}
    slim = deepcopy(snapshot)
    slim.pop("updated_at", None)
    icloud = slim.get("icloud")
    if isinstance(icloud, dict):
        icloud.pop("checked_at", None)
    slim.pop("rate", None)
    return json_dumps(slim, sort_keys=True, ensure_ascii=False)


def _commit_message(snapshot: dict[str, Any]) -> str:
    phase = str(snapshot.get("phase") or "unknown")
    msg = _strip_pathish(str(snapshot.get("message") or ""))
    if msg:
        return f"{phase}: {msg}"[:120]
    return phase


def _sync_map_viewer_files(repo_root: Path) -> list[str]:
    """Copy standalone map UI into status repo (same look as offload dashboard)."""
    synced: list[str] = []
    for src, name in ((MAP_VIEWER_SRC, "map.html"), (MAP_INDEX_SRC, "index.html")):
        if not src.is_file():
            continue
        dest = repo_root / name
        text = src.read_text(encoding="utf-8")
        if not dest.is_file() or dest.read_text(encoding="utf-8") != text:
            dest.write_text(text, encoding="utf-8")
        synced.append(name)
    return synced


def publish_snapshot(
    snapshot: dict[str, Any],
    *,
    map_data: dict[str, Any] | None = None,
    repo: Path | None = None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Write status.json, optional map.json, git commit/push. Returns True on success."""

    def emit(text: str) -> None:
        if log:
            log(text)

    root = (repo or DEFAULT_REPO).resolve()
    if not (root / ".git").is_dir():
        emit(f"снимок выгрузки: нет git в {root}")
        return False

    root.mkdir(parents=True, exist_ok=True)
    path = root / "status.json"
    tmp = root / "status.tmp"
    tmp.write_text(
        json_dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(path)

    paths = ["status.json"]
    if map_data is not None:
        map_path = root / "map.json"
        map_tmp = root / "map.tmp"
        map_tmp.write_text(
            json_dumps(map_data, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        map_tmp.replace(map_path)
        paths.append("map.json")
        paths.extend(_sync_map_viewer_files(root))
    else:
        paths.extend(_sync_map_viewer_files(root))

    env = os.environ.copy()
    msg = _commit_message(snapshot)
    try:
        add = subprocess.run(
            ["git", "-C", str(root), "add", *paths],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SEC,
            env=env,
        )
        if add.returncode != 0:
            emit(f"снимок выгрузки: git add: {add.stderr.strip()}")
            return False
        commit = subprocess.run(
            ["git", "-C", str(root), "commit", "-m", msg],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SEC,
            env=env,
        )
        committed = commit.returncode == 0
        if not committed:
            combined = (commit.stdout + commit.stderr).lower()
            if "nothing to commit" not in combined:
                emit(f"снимок выгрузки: commit: {commit.stderr.strip() or commit.stdout}")
                return False
        if committed:
            push = subprocess.run(
                ["git", "-C", str(root), "push"],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SEC,
                env=env,
            )
            if push.returncode != 0:
                emit(f"снимок выгрузки: push: {push.stderr.strip() or push.stdout}")
                return False
    except (OSError, subprocess.TimeoutExpired) as exc:
        emit(f"снимок выгрузки: {exc}")
        return False
    emit(f"снимок выгрузки: опубликован ({msg})")
    return True


class StatusPublisher:
    def __init__(
        self,
        log: Callable[[str], None] | None = None,
        map_supplier: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._log = log
        self._map_supplier = map_supplier
        self._lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._last_phase_published: str | None = None
        self._last_publish_at = 0.0
        self._boot_published = False
        self._last_fingerprint: str | None = None
        self._last_map_stamp: str | None = None
        self._missing_repo_logged = False
        self._pending: dict[str, Any] | None = None

    def offer(self, raw_status: dict[str, Any]) -> None:
        repo = DEFAULT_REPO.resolve()
        if not (repo / ".git").is_dir():
            if not self._missing_repo_logged:
                self._missing_repo_logged = True
                if self._log:
                    self._log(f"снимок выгрузки: нет репозитория {repo}")
            return

        snapshot = redact_status(raw_status)
        phase = str(snapshot.get("phase") or "")
        fp = _fingerprint(snapshot)
        now = time.time()
        with self._lock:
            if not self._boot_published:
                publish = True
            elif phase != self._last_phase_published:
                publish = True
            elif now - self._last_publish_at >= PUBLISH_INTERVAL_SEC:
                publish = True
            else:
                publish = False
            if not publish:
                return
            self._pending = snapshot

        threading.Thread(
            target=self._drain,
            name="icloud-status-publish",
            daemon=True,
        ).start()

    def _drain(self) -> None:
        if not self._worker_lock.acquire(blocking=False):
            return
        try:
            while True:
                with self._lock:
                    snap = self._pending
                    self._pending = None
                    if snap is None:
                        return
                map_data = None
                if self._map_supplier:
                    try:
                        map_data = self._map_supplier()
                    except Exception as exc:  # noqa: BLE001
                        if self._log:
                            self._log(f"снимок выгрузки: карта: {exc}")
                fp = _fingerprint(snap)
                map_stamp = str((map_data or {}).get("stamp") or "")
                with self._lock:
                    if (
                        self._boot_published
                        and str(snap.get("phase") or "") == self._last_phase_published
                        and fp == self._last_fingerprint
                        and map_stamp == self._last_map_stamp
                    ):
                        self._last_publish_at = time.time()
                        if self._pending is None:
                            return
                        continue
                ok = publish_snapshot(snap, map_data=map_data, log=self._log)
                if ok:
                    phase = str(snap.get("phase") or "")
                    with self._lock:
                        self._boot_published = True
                        self._last_phase_published = phase
                        self._last_publish_at = time.time()
                        self._last_fingerprint = fp
                        self._last_map_stamp = map_stamp
                with self._lock:
                    if self._pending is None:
                        return
        finally:
            self._worker_lock.release()


_publisher: StatusPublisher | None = None
_publisher_guard = threading.Lock()


def get_status_publisher(
    log: Callable[[str], None] | None = None,
    map_supplier: Callable[[], dict[str, Any]] | None = None,
) -> StatusPublisher:
    global _publisher
    with _publisher_guard:
        if _publisher is None:
            _publisher = StatusPublisher(log=log, map_supplier=map_supplier)
        else:
            if log:
                _publisher._log = log
            if map_supplier:
                _publisher._map_supplier = map_supplier
        return _publisher


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--once",
        action="store_true",
        help="read Output/iCloudOffload/status.json and publish now",
    )
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    args = ap.parse_args()
    if not args.once:
        ap.print_help()
        return 1
    from icloud_offload_work import (  # noqa: PLC0415
        DEFAULT_BACKUP_ROOT,
        build_file_map_payload,
    )

    src = args.state_dir / "status.json"
    raw = json.loads(src.read_text(encoding="utf-8"))
    upload_src = args.state_dir / "upload_status.json"
    upload_raw = {}
    if upload_src.is_file():
        try:
            upload_raw = json.loads(upload_src.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    snap = build_publish_snapshot(raw, upload_raw)
    phase = str(raw.get("phase") or "idle")
    map_data = build_file_map_payload(
        state_dir=args.state_dir,
        backup_root=DEFAULT_BACKUP_ROOT,
        phase=phase,
    )
    ok = publish_snapshot(snap, map_data=map_data, repo=args.repo, log=print)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())