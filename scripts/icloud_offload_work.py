"""K-DATA / K-DATA-2 → iCloud Drive/BACKUP copy, verify, upload wait, evict."""

from __future__ import annotations

import fcntl
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from icloud_offload_status import (  # noqa: E402
    ThreadHints,
    overlay_icloud_link_queue,
    overlay_live_backup_queue,
    prefer_fresh_icloud_link,
    reconcile_offload_snapshot,
)
from icloud_status_publish import get_status_publisher  # noqa: E402
from json_utf8 import dumps as json_dumps, utf8_bytes, utf8_text  # noqa: E402
from kingston_volumes import (  # noqa: E402
    ensure_all_readonly,
    remount_readonly,
    remount_readwrite,
    volume_is_available,
    volume_is_readonly,
)
from uploader import sanitize_filename  # noqa: E402

RUNNING_COPY_PHASES = frozenset(
    {"copying", "paused", "waiting_ssd", "scanning", "cleanup", "reconnecting"}
)
COPY_JOB_ACTIVE_PHASES = frozenset(
    {"copying", "scanning", "waiting_ssd", "cleanup", "reconnecting"}
)
CLEANUP_VOLUME_RELEASE_SEC = 300.0


class ReplanAfterCleanup(Exception):
    """Copy loop should rebuild the queue from a fresh scan."""

DEFAULT_STATE_DIR = ROOT / "Output" / "iCloudOffload"
DEFAULT_ICLOUD_CACHE_DIR = (
    Path.home() / "Library" / "Caches" / "023_AutoPilot" / "icloud"
)
LEGACY_PARTIALS_DIR = DEFAULT_STATE_DIR / "partials"
ICLOUD_ROOT = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs"
# BACKUP/ broke iCloud uploads (files uploaded outside, stuck after move back).
DEFAULT_BACKUP_ROOT = ICLOUD_ROOT / "BACKUP_V2"
# Large SSD files stay off CloudDocs; heal moves small stuck locals via _offload_batch.
QUARANTINE_LOCAL_MIN_BYTES = 100 * 1024 * 1024
# Do not flood bird: restore at most one large quarantine file per pass when BACKUP already holds bytes.
QUARANTINE_RESTORE_MAX_LARGE = 1
QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES = 5 * 1024**3
QUARANTINE_LOCAL_DIR = DEFAULT_ICLOUD_CACHE_DIR / "quarantine_local"
LEGACY_QUARANTINE_LOCAL_DIR = DEFAULT_STATE_DIR / "quarantine_local"
# Локальные копии, которые так и не ушли в iCloud (в кэше, не в репозитории).
UPLOAD_SHELF_DIR = DEFAULT_ICLOUD_CACHE_DIR / "upload_shelf"
LEGACY_UPLOAD_SHELF_DIR = DEFAULT_STATE_DIR / "upload_shelf"
OFFLOAD_BATCH_DIR = ICLOUD_ROOT / "_offload_batch"
BATCH_HEAL_CHUNK = 15
BATCH_HEAL_WAIT_SEC = 120.0

CHUNK_SIZE = 8 * 1024 * 1024
RESERVE_BYTES = 15 * 1024**3
MAX_BATCH_BYTES = 40 * 1024**3
UPLOAD_POLL_SEC = 5.0
UPLOAD_TIMEOUT_SEC = 7 * 24 * 3600
CLOUD_RETRY_SEC = 15.0
EVICT_PARALLEL = 8
EVICT_MIN_INTERVAL = 15.0
# Stall: no bird/cloudd upload sockets and queue bytes not shrinking.
# Keep shorter than before — nsurlsessiond traffic must not mask a hang.
BIRD_STALL_SEC = 180.0
ZERO_ISZ_STUCK_SEC = 180.0
_ZERO_ISZ_HEAL_COOLDOWN = 300.0
BIRD_RESTART_COOLDOWN_SEC = 120.0
BIRD_NUDGE_AFTER_RESTART = 8
JUNK_FILE_NAMES = frozenset({"Thumbs.db", "ehthumbs.db", "desktop.ini"})
F_NOCACHE = 48  # macOS fcntl: read source without polluting page cache
WAIT_SSD_POLL_SEC = 3.0
SCAN_TICK_EVERY_SEC = 5.0
SCAN_TICK_EVERY_FILES = 2000
SCAN_HEARTBEAT_SEC = 10.0
SCAN_CACHE_META = "scan_cache.json"
# Только само копирование с SSD: пауза и ожидание iCloud скорость не разбавляют.
RATE_ACTIVE_PHASES = frozenset({"copying"})
# Заливка: iCloud может принимать файлы, пока пачка ещё копируется.
DATALESS_RATE_ACTIVE_PHASES = frozenset({"copying"})
DATALESS_POLL_SEC = UPLOAD_POLL_SEC

SKIP_DIR_NAMES = frozenset(
    {
        "$RECYCLE.BIN",
        "System Volume Information",
        ".Trashes",
        ".Spotlight-V100",
        ".fseventsd",
        ".TemporaryItems",
    }
)

VOLUMES: tuple[tuple[str, Path], ...] = (
    ("K-DATA", Path("/Volumes/K-DATA")),
    ("K-DATA-2", Path("/Volumes/K-DATA-2")),
)


def volume_mount_status() -> dict[str, dict[str, Any]]:
    """Live volume cards: listable mount, not a ghost /Volumes point after USB yank."""
    out: dict[str, dict[str, Any]] = {}
    for name, path in VOLUMES:
        available = volume_is_available(path)
        out[name] = {
            "path": str(path),
            "exists": available or path.is_dir(),
            "mounted": available,
            "read_only": volume_is_readonly(path) if available else None,
        }
    return out


def missing_volume_names() -> list[str]:
    return [
        name
        for name, path in VOLUMES
        if not path.is_dir() or not os.path.ismount(path)
    ]


def usable_volume_names() -> list[str]:
    return [
        name
        for name, path in VOLUMES
        if volume_is_available(path) and volume_is_readonly(path)
    ]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def disk_free_bytes(path: Path | None = None) -> int:
    path = path or Path("/")
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


SF_DATALESS = 0x40000000
PARTIAL_TAG = ".icloud-offload.partial"
STAGE_RANK = {"copied": 1, "uploaded": 2, "guaranteed": 3, "quarantined": 1}
PACKAGE_SUFFIXES = frozenset(
    {
        ".app",
        ".appex",
        ".bundle",
        ".framework",
        ".kext",
        ".nib",
        ".plugin",
        ".qlgenerator",
        ".xpc",
    }
)
_GUID_TMP_RE = re.compile(r"^\{[0-9A-Fa-f-]{8,}\}\.tmp$")
_HEX_TMP_RE = re.compile(r"^[0-9A-Fa-f]{8,}\.tmp$")


def is_dataless(path: Path) -> bool:
    try:
        return bool(os.stat(path).st_flags & SF_DATALESS)
    except (OSError, AttributeError):
        return False


def should_skip_name(name: str, *, is_dir: bool) -> bool:
    if name in SKIP_DIR_NAMES:
        return True
    if not is_dir and name == ".DS_Store":
        return True
    if not is_dir and name.startswith("._"):
        return True
    if not is_dir and (name.startswith("~$") or name in JUNK_FILE_NAMES):
        return True
    return False


def is_sync_junk(name: str, size: int | None = None) -> bool:
    """Office lock files and temps that wedge bird's upload queue."""
    if name.startswith("~$") or name in JUNK_FILE_NAMES:
        return True
    lower = name.lower()
    if not lower.endswith(".tmp"):
        return False
    if size == 0 or name.startswith("~") or lower.endswith(".pst.tmp"):
        return True
    return bool(_GUID_TMP_RE.match(name) or _HEX_TMP_RE.match(name))


def enclosing_package(path: Path) -> Path | None:
    """Outermost .app/.bundle/… directory containing this path, if any."""
    found: Path | None = None
    for current in (path, *path.parents):
        if current.suffix.lower() not in PACKAGE_SUFFIXES:
            continue
        try:
            if current.is_dir():
                found = current
        except OSError:
            continue
    return found


def enclosing_package_suffix(path: Path) -> Path | None:
    """Like ``enclosing_package`` without per-component ``is_dir`` (scan hot path)."""
    found: Path | None = None
    for current in (path, *path.parents):
        if current.suffix.lower() in PACKAGE_SUFFIXES:
            found = current
    return found


def is_package_dir(path: Path) -> bool:
    try:
        return path.is_dir() and path.suffix.lower() in PACKAGE_SUFFIXES
    except OSError:
        return False


def _iter_package_files(pkg: Path) -> Iterable[tuple[str, Path, int]]:
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = [d for d in dirnames if not should_skip_name(d, is_dir=True)]
        for name in sorted(filenames):
            if should_skip_name(name, is_dir=False):
                continue
            fpath = Path(dirpath) / name
            try:
                st = fpath.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            if is_sync_junk(name, st.st_size):
                continue
            yield fpath.relative_to(pkg).as_posix(), fpath, int(st.st_size)


def package_size_bytes(pkg: Path) -> int:
    return sum(size for _, _, size in _iter_package_files(pkg))


def sha256_package(pkg: Path) -> tuple[int, str]:
    total = 0
    h = hashlib.sha256()
    for relpath, fpath, size in _iter_package_files(pkg):
        h.update(utf8_bytes(relpath))
        h.update(b"\0")
        with fpath.open("rb") as rf:
            while True:
                block = rf.read(CHUNK_SIZE)
                if not block:
                    break
                h.update(block)
        total += size
    return total, h.hexdigest()


def dest_matches_entry(dest: Path, entry: FileEntry) -> bool:
    try:
        if entry.package:
            return dest.is_dir() and package_size_bytes(dest) == entry.size
        return dest.is_file() and dest.stat().st_size == entry.size
    except OSError:
        return False


def scan_cache_enabled() -> bool:
    return os.environ.get("ICLOUD_OFFLOAD_SCAN_CACHE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def volume_mount_id(vol_path: Path) -> tuple[int, int]:
    st = os.stat(vol_path)
    return int(st.st_dev), int(st.st_ino)


def clear_scan_cache(state_dir: Path) -> None:
    (state_dir / SCAN_CACHE_META).unlink(missing_ok=True)


def save_scan_cache(
    state_dir: Path, summary: ScanSummary, inventory_path: Path
) -> None:
    vol_map = dict(VOLUMES)
    try:
        inv_st = inventory_path.stat()
        inv_tag = (inv_st.st_mtime_ns, inv_st.st_size)
    except OSError:
        inv_tag = (0, 0)
    meta: dict[str, Any] = {
        "updated_at": utc_now(),
        "files_total": len(summary.files),
        "bytes_total": sum(e.size for e in summary.files),
        "skipped_symlinks": summary.skipped_symlinks,
        "skipped_other": summary.skipped_other,
        "inventory_mtime_ns": inv_tag[0],
        "inventory_size": inv_tag[1],
        "volumes": {},
    }
    for vol_name, stats in summary.volumes.items():
        vol_path = vol_map.get(vol_name)
        dev_ino = volume_mount_id(vol_path) if vol_path and vol_path.is_dir() else (0, 0)
        meta["volumes"][vol_name] = {
            "dev": dev_ino[0],
            "ino": dev_ino[1],
            **stats,
        }
    path = state_dir / SCAN_CACHE_META
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json_dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_scan_cache(
    state_dir: Path,
    inventory_path: Path,
) -> ScanSummary | None:
    if not scan_cache_enabled():
        return None
    meta_path = state_dir / SCAN_CACHE_META
    if not meta_path.is_file() or not inventory_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        inv_st = inventory_path.stat()
    except (OSError, json.JSONDecodeError):
        return None
    if int(meta.get("inventory_mtime_ns") or -1) != inv_st.st_mtime_ns:
        return None
    if int(meta.get("inventory_size") or -1) != inv_st.st_size:
        return None
    vol_map = dict(VOLUMES)
    vol_meta = meta.get("volumes") or {}
    for vol_name, _path in VOLUMES:
        if not vol_map[vol_name].is_dir() or not os.path.ismount(vol_map[vol_name]):
            return None
        stored = vol_meta.get(vol_name)
        if not stored or stored.get("missing"):
            return None
        dev, ino = volume_mount_id(vol_map[vol_name])
        if dev != int(stored.get("dev") or -1) or ino != int(stored.get("ino") or -1):
            return None
    rows = read_inventory(inventory_path)
    if len(rows) != int(meta.get("files_total") or -1):
        return None
    summary = ScanSummary()
    summary.skipped_symlinks = int(meta.get("skipped_symlinks") or 0)
    summary.skipped_other = int(meta.get("skipped_other") or 0)
    summary.volumes = {
        name: {
            "files": int((vol_meta.get(name) or {}).get("files") or 0),
            "bytes": int((vol_meta.get(name) or {}).get("bytes") or 0),
            "missing": int((vol_meta.get(name) or {}).get("missing") or 0),
        }
        for name, _ in VOLUMES
    }
    for volume, rel, size, package in rows:
        root = vol_map.get(volume)
        if not root:
            return None
        src = root / rel
        if not package and is_package_dir(src):
            package = True
        summary.files.append(
            FileEntry(
                volume=volume,
                rel=rel,
                src=src,
                size=size,
                package=package,
            )
        )
    cached_bytes = int(meta.get("bytes_total") or -1)
    if cached_bytes != sum(e.size for e in summary.files):
        return None
    summary.files.sort(key=lambda e: (e.volume, e.rel))
    return summary


def has_local_bytes(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if getattr(st, "st_flags", 0) & SF_DATALESS:
        return False
    return getattr(st, "st_blocks", 1) > 0


def dirty_stale_packages(root: Path) -> int:
    """Touch packages with leftover local files so bird re-uploads the bundle."""
    if not root.is_dir():
        return 0
    packages: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        folder = Path(dirpath)
        pkg = enclosing_package(folder)
        if pkg is None:
            continue
        if pkg in packages:
            dirnames.clear()
            continue
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            if is_sync_junk(name):
                continue
            if has_local_bytes(folder / name):
                packages.add(pkg)
                dirnames.clear()
                break
    nudged = 0
    for pkg in packages:
        try:
            os.utime(pkg, None)
            contents = pkg / "Contents"
            if contents.is_dir():
                os.utime(contents, None)
            nudged += 1
        except OSError:
            continue
    return nudged


def upload_settled(path: Path) -> bool:
    """True when iCloud has the file and local bytes may be evicted."""
    if not path.exists():
        return False
    if is_dataless(path) and not has_local_bytes(path):
        return True
    info = icloud_item_upload_info(path)
    if info is not None and info[0]:
        return True
    return False


def upload_still_local(path: Path) -> bool:
    """True while this file or package still occupies local bytes."""
    pkg = enclosing_package(path)
    if pkg is None:
        return has_local_bytes(path)
    if path != pkg:
        return has_local_bytes(path)
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            if is_sync_junk(name):
                continue
            if has_local_bytes(Path(dirpath) / name):
                return True
    return False


@dataclass
class FileEntry:
    volume: str
    rel: str
    src: Path
    size: int
    package: bool = False

    @property
    def key(self) -> str:
        return f"{self.volume}:{self.rel}"


@dataclass
class ScanSummary:
    volumes: dict[str, dict[str, int]] = field(default_factory=dict)
    files: list[FileEntry] = field(default_factory=list)
    skipped_symlinks: int = 0
    skipped_other: int = 0


def scan_plan_totals(files: Iterable[FileEntry]) -> tuple[int, int]:
    """Unique plan keys — scan rows may repeat the same volume:rel."""
    by_key: dict[str, int] = {}
    for entry in files:
        key = entry.key
        size = int(entry.size)
        prev = by_key.get(key)
        if prev is None or size > prev:
            by_key[key] = size
    return len(by_key), sum(by_key.values())


def apply_scan_plan_totals_to_progress(
    progress: dict[str, Any], files: Iterable[FileEntry]
) -> dict[str, Any]:
    plan_files, plan_bytes = scan_plan_totals(files)
    if plan_files <= 0:
        return progress
    out = dict(progress)
    out["files_total"] = plan_files
    out["bytes_total"] = plan_bytes
    out["files_done"] = min(int(out.get("files_done") or 0), plan_files)
    out["bytes_done"] = min(int(out.get("bytes_done") or 0), plan_bytes)
    return out


def sanitize_backup_relpath(rel: str) -> str:
    if not rel:
        return rel
    return str(Path(*[sanitize_filename(p) for p in Path(rel).parts]))


_KNOWN_SURROGATE_UNIT_PAIRS: dict[str, str] = {
    "\udcd0\udc9d": "Н",
    "\udcd0\udc9e": "О",
}


def decode_surrogate_pairs(text: str) -> str:
    """APFS / JSON inventory may store raw UTF-16 code units as scalars."""
    for bad, good in _KNOWN_SURROGATE_UNIT_PAIRS.items():
        text = text.replace(bad, good)
    out: list[str] = []
    i = 0
    while i < len(text):
        if (
            i + 1 < len(text)
            and 0xD800 <= ord(text[i]) <= 0xDBFF
            and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF
        ):
            hi, lo = ord(text[i]), ord(text[i + 1])
            cp = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
            out.append(chr(cp))
            i += 2
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def repair_mojibake_basename(name: str) -> str:
    """Box-drawing / тДЦ filenames on SSD → readable basename in cloud."""
    if not re.search(r"[\u2500-\u25ff]|тДЦ", name):
        return name
    m = re.search(r"тДЦ_?(\d+(?:\.\d+)?)", name)
    num = (
        m.group(1)
        if m
        else hashlib.sha256(utf8_bytes(name)).hexdigest()[:8]
    )
    return f"Приложение_№_{num}{Path(name).suffix}"


def inventory_cloud_relpath(rel: str) -> str:
    """Relative path under BACKUP_V2 / Яндекс (may differ from SSD scan path)."""
    rel = decode_surrogate_pairs(rel)
    parts = list(Path(rel).parts)
    if parts:
        fixed = repair_mojibake_basename(parts[-1])
        if fixed != parts[-1]:
            parts[-1] = fixed
            rel = str(Path(*parts))
    return sanitize_backup_relpath(rel)


def disk_rel_key(volume: str, source_rel: str) -> str:
    return f"{volume}:{inventory_cloud_relpath(source_rel)}"


def resolve_manifest_key(
    volume: str, disk_rel: str, manifest: dict[str, dict[str, Any]]
) -> str | None:
    direct = f"{volume}:{disk_rel}"
    if direct in manifest:
        return direct
    prefix = f"{volume}:"
    for mk in manifest:
        if not mk.startswith(prefix):
            continue
        src = mk[len(prefix) :]
        if sanitize_backup_relpath(src) == disk_rel:
            return mk
    return None


def dest_for(entry: FileEntry, backup_root: Path) -> Path:
    return backup_root / entry.volume / Path(inventory_cloud_relpath(entry.rel))


def locate_dest(entry: FileEntry, backup_root: Path) -> Path:
    """Canonical backup path, or a same-parent sibling when the FS truncated the basename."""
    dest = dest_for(entry, backup_root)
    if dest_matches_entry(dest, entry):
        return dest
    parent = dest.parent
    if not parent.is_dir():
        return dest
    try:
        for child in parent.iterdir():
            if child == dest:
                continue
            if dest_matches_entry(child, entry):
                return child
    except OSError:
        pass
    return dest


def bind_present_dest(
    volume: str,
    rel: str,
    size: int,
    present: dict[str, Path],
    backup_root: Path,
) -> str | None:
    """Alias present[canonical] onto dest; truncated sibling via locate_dest.

    Returns the actual present key of the dest file, or None if missing.
    """
    disk_key = disk_rel_key(volume, rel)
    if disk_key in present:
        return disk_key
    entry = FileEntry(volume=volume, rel=rel, src=Path("."), size=size)
    located = locate_dest(entry, backup_root)
    if not dest_matches_entry(located, entry):
        return None
    present[disk_key] = located
    try:
        rel_p = located.relative_to(backup_root)
    except ValueError:
        return disk_key
    parts = rel_p.parts
    if len(parts) < 2:
        return disk_key
    return f"{parts[0]}:{Path(*parts[1:]).as_posix()}"


def quarantine_dest_for(
    entry: FileEntry, quarantine_root: Path | None = None
) -> Path:
    root = quarantine_root or QUARANTINE_LOCAL_DIR
    return root / entry.volume / Path(entry.rel)


def copy_dest_for(entry: FileEntry, backup_root: Path) -> Path:
    return dest_for(entry, backup_root)


def quarantine_has_pending(_state_dir: Path | None = None) -> bool:
    """True when quarantine_local still holds files waiting to return to BACKUP."""
    qlog = QUARANTINE_LOCAL_DIR / "quarantine.jsonl"
    if qlog.is_file():
        for line in qlog.read_text(encoding="utf-8").splitlines():
            if line.strip():
                return True
    base = QUARANTINE_LOCAL_DIR
    if not base.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if name == "quarantine.jsonl":
                continue
            path = Path(dirpath) / name
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return True
            except OSError:
                continue
    return False


def quarantine_has_verified_copy(entry: FileEntry, state_dir: Path | None = None) -> bool:
    """True when a verified-size copy lives only in quarantine_local (not in BACKUP)."""
    del state_dir
    qdest = quarantine_dest_for(entry, QUARANTINE_LOCAL_DIR)
    try:
        return qdest.is_file() and qdest.stat().st_size == entry.size
    except OSError:
        return False


def quarantine_path_from_record(rel: str, rec: dict[str, Any]) -> Path:
    """Resolve on-disk quarantine path (cache, legacy Output, or dst in journal)."""
    dst_field = str(rec.get("dst") or "").strip()
    candidates: list[Path] = []
    if rec.get("kind") == "app_bundle":
        candidates.append(QUARANTINE_LOCAL_DIR / rel)
    if dst_field:
        p = Path(dst_field)
        if p.is_absolute():
            candidates.append(p)
        else:
            candidates.append(ROOT / dst_field)
            candidates.append(Path.home() / dst_field)
    candidates.extend(
        (
            QUARANTINE_LOCAL_DIR / rel,
            LEGACY_QUARANTINE_LOCAL_DIR / rel,
        )
    )
    for path in candidates:
        if path.exists():
            return path
    return QUARANTINE_LOCAL_DIR / rel


def append_quarantine_record(
    state_dir: Path, entry: FileEntry, dst: Path
) -> None:
    del state_dir
    log_path = QUARANTINE_LOCAL_DIR / "quarantine.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst_field = str(dst.relative_to(Path.home()))
    except ValueError:
        dst_field = str(dst)
    row = {
        "rel": f"{entry.volume}/{entry.rel}",
        "bytes": entry.size,
        "dst": dst_field,
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json_dumps(row, ensure_ascii=False) + "\n")


def shelf_dest_for_backup_path(backup_root: Path, path: Path) -> Path | None:
    try:
        rel = path.relative_to(backup_root)
    except ValueError:
        return None
    if len(rel.parts) < 2:
        return None
    return UPLOAD_SHELF_DIR / rel


def append_shelf_record(
    state_dir: Path, entry: FileEntry, dst: Path, reason: str
) -> None:
    del state_dir  # журнал полки в кэше
    log_path = UPLOAD_SHELF_DIR / "shelf.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst_field = str(dst.relative_to(Path.home()))
    except ValueError:
        dst_field = str(dst)
    row = {
        "rel": f"{entry.volume}/{entry.rel}",
        "bytes": entry.size,
        "dst": dst_field,
        "reason": reason,
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json_dumps(row, ensure_ascii=False) + "\n")


def move_failed_upload_to_shelf(
    path: Path,
    *,
    backup_root: Path,
    state_dir: Path,
    entry: FileEntry,
    reason: str,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Move a still-local BACKUP file to upload_shelf (never delete user bytes)."""
    log_fn = log or _bird_stall_log
    if not path.exists() or not upload_still_local(path):
        return False
    shelf = shelf_dest_for_backup_path(backup_root, path)
    if shelf is None:
        return False
    shelf.parent.mkdir(parents=True, exist_ok=True)
    try:
        if shelf.is_file() and path.is_file() and shelf.stat().st_size == path.stat().st_size:
            path.unlink()
            log_fn(f"полка: дубликат в BACKUP убран {entry.volume}/{entry.rel}")
            return True
        if shelf.exists():
            suffix = f".{int(time.time())}"
            shelf = shelf.with_name(shelf.name + suffix)
        os.replace(path, shelf)
    except OSError as exc:
        log_fn(f"полка: не перенёс {entry.volume}/{entry.rel}: {exc}")
        return False
    append_shelf_record(state_dir, entry, shelf, reason)
    record_upload_failure(
        state_dir,
        entry,
        reason,
        where=str(shelf),
    )
    try_mirror_failed_upload_to_yandex(
        state_dir,
        entry,
        reason,
        where=str(shelf),
        backup_root=backup_root,
        log=log_fn,
    )
    log_fn(f"полка: {entry.volume}/{entry.rel} → вне iCloud")
    return True


def _shelve_offload_batch_leftovers(
    staging: Path, state_dir: Path, log: Callable[[str], None] | None
) -> int:
    """Move stuck _offload_batch staging files to upload_shelf instead of deleting."""
    del state_dir
    log_fn = log or _bird_stall_log
    if not staging.is_dir():
        return 0
    shelf_dir = UPLOAD_SHELF_DIR / "_offload_batch"
    shelf_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for old in list(staging.iterdir()):
        dest = shelf_dir / old.name
        try:
            if dest.exists():
                if dest.is_dir():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
            shutil.move(str(old), str(dest))
            moved += 1
            log_fn(f"batch: остаток на полку {old.name}")
        except OSError as exc:
            log_fn(f"batch: не убрал staging {old.name}: {exc}")
    return moved


def drop_large_backup_when_quarantined(
    backup_root: Path, state_dir: Path | None = None
) -> int:
    """Move local BACKUP copies ≥100MB to upload_shelf when quarantine already holds them."""
    del state_dir
    qroot = QUARANTINE_LOCAL_DIR
    if not backup_root.is_dir() or not qroot.is_dir():
        return 0
    removed = 0
    for dirpath, dirnames, filenames in os.walk(backup_root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if st.st_size < QUARANTINE_LOCAL_MIN_BYTES:
                continue
            if getattr(st, "st_blocks", 1) == 0:
                continue
            try:
                rel = path.relative_to(backup_root)
            except ValueError:
                continue
            qpath = qroot / rel
            try:
                if not qpath.is_file() or qpath.stat().st_size != st.st_size:
                    continue
            except OSError:
                continue
            shelf = UPLOAD_SHELF_DIR / rel
            shelf.parent.mkdir(parents=True, exist_ok=True)
            try:
                if shelf.exists():
                    path.unlink()
                else:
                    os.replace(path, shelf)
            except OSError:
                continue
            removed += 1
    return removed


def _hold_large_quarantine(state_dir: Path | None) -> bool:
    if state_dir is None:
        return False
    path = state_dir / "upload_control.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and bool(data.get("hold_large_quarantine"))


def trim_large_backup_inflight(
    backup_root: Path,
    state_dir: Path | None = None,
    *,
    log: Callable[[str], None] | None = None,
) -> int:
    """Park extra ≥100MB locals in quarantine so bird uploads one large at a time."""
    log_fn = log or _bird_stall_log
    sd = state_dir or DEFAULT_STATE_DIR
    qroot = QUARANTINE_LOCAL_DIR
    qroot.mkdir(parents=True, exist_ok=True)
    manifest_path = sd / "manifest.jsonl"
    manifest = load_manifest(manifest_path)
    if not backup_root.is_dir():
        return 0
    sized: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(backup_root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if st.st_size < QUARANTINE_LOCAL_MIN_BYTES:
                continue
            if getattr(st, "st_blocks", 1) == 0:
                continue
            sized.append((int(st.st_size), path))
    sized.sort(key=lambda t: t[0])
    kept_n = 0
    kept_bytes = 0
    moved = 0
    for sz, path in sized:
        if (
            kept_n < QUARANTINE_RESTORE_MAX_LARGE
            and kept_bytes + sz <= QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES
        ):
            kept_n += 1
            kept_bytes += sz
            continue
        try:
            rel = path.relative_to(backup_root)
        except ValueError:
            continue
        if len(rel.parts) < 2:
            continue
        qpath = qroot / rel
        qpath.parent.mkdir(parents=True, exist_ok=True)
        try:
            if qpath.exists():
                path.unlink()
            else:
                os.replace(path, qpath)
        except OSError:
            continue
        volume = rel.parts[0]
        entry = FileEntry(
            volume=volume,
            rel=Path(*rel.parts[1:]).as_posix(),
            src=path,
            size=sz,
        )
        append_quarantine_record(sd, entry, qpath)
        moved += 1
        log_fn(f"очередь заливки: в карантин {rel}")
    return moved


def restore_quarantine_locals_to_backup(
    backup_root: Path,
    state_dir: Path | None = None,
    *,
    log: Callable[[str], None] | None = None,
) -> int:
    """Move quarantine_local back into BACKUP so the upload worker can push them to iCloud."""
    log_fn = log or _bird_stall_log
    sd = state_dir or DEFAULT_STATE_DIR
    if _hold_large_quarantine(sd):
        return 0
    qroot = QUARANTINE_LOCAL_DIR
    manifest_path = sd / "manifest.jsonl"
    manifest = load_manifest(manifest_path)
    log_file = qroot / "quarantine.jsonl"
    if not log_file.is_file():
        return 0
    by_rel: dict[str, dict[str, Any]] = {}
    for line in log_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        rel = str(rec.get("rel") or "").strip()
        if rel:
            by_rel[rel] = rec
    restored = 0
    kept: list[dict[str, Any]] = []
    inflight = int(backup_local_queue_snapshot(backup_root).get("bytes") or 0)
    large_restored = 0
    anchored_or_failed = upload_failure_keys(sd)
    items = sorted(
        by_rel.items(),
        key=lambda pair: int(pair[1].get("bytes") or 0),
    )
    for rel, rec in items:
        qpath = quarantine_path_from_record(rel, rec)
        parts = rel.split("/", 1)
        if len(parts) == 2:
            vol, rrel = parts[0], parts[1]
            fail_key = f"{vol}:{rrel}"
            size_hint = int(rec.get("bytes") or 0)
            if has_yandex_anchor(vol, rrel, size_hint):
                if qpath.exists():
                    try:
                        if qpath.is_dir():
                            shutil.rmtree(qpath)
                        else:
                            qpath.unlink(missing_ok=True)
                    except OSError:
                        kept.append(rec)
                continue
            if fail_key in anchored_or_failed:
                kept.append(rec)
                continue
            dest = backup_root / parts[0] / Path(sanitize_backup_relpath(parts[1]))
        else:
            dest = backup_root / rel
        if not qpath.exists():
            log_fn(f"карантин: нет на диске {rel}")
            kept.append(rec)
            continue
        prev_key = ""
        parts = rel.split("/", 1)
        if len(parts) == 2:
            prev_key = f"{parts[0]}:{parts[1]}"
        prev = manifest.get(prev_key) or {}
        size_hint = int(rec.get("bytes") or prev.get("size") or 0)
        if size_hint <= 0:
            try:
                size_hint = qpath.stat().st_size if qpath.is_file() else 0
            except OSError:
                size_hint = 0
        large = size_hint >= QUARANTINE_LOCAL_MIN_BYTES
        if large:
            if inflight >= QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES:
                kept.append(rec)
                continue
            if large_restored >= QUARANTINE_RESTORE_MAX_LARGE:
                kept.append(rec)
                continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if qpath.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.move(str(qpath), str(dest))
            else:
                _commit_file_into_backup(qpath, dest)
                if qpath.is_file():
                    qpath.unlink(missing_ok=True)
        except OSError as exc:
            log_fn(f"карантин: не вернул {rel}: {exc}")
            kept.append(rec)
            continue
        parts = rel.split("/", 1)
        if len(parts) != 2:
            restored += 1
            log_fn(f"карантин → очередь: {rel}")
            continue
        volume, rrel = parts[0], parts[1]
        key = f"{volume}:{rrel}"
        prev = manifest.get(key) or {}
        size = int(rec.get("bytes") or prev.get("size") or 0)
        if size <= 0:
            try:
                size = dest.stat().st_size if dest.is_file() else sum(
                    f.stat().st_size for f in dest.rglob("*") if f.is_file()
                )
            except OSError:
                size = 0
        row = {
            "key": key,
            "volume": volume,
            "rel": rrel,
            "size": size,
            "sha256": prev.get("sha256") or "",
            "stage": "copied",
            "verified_at": utc_now(),
        }
        append_manifest(manifest_path, row)
        manifest[key] = row
        restored += 1
        if large:
            large_restored += 1
            inflight += size_hint if size_hint > 0 else 0
        log_fn(f"карантин → очередь: {rel}")
    log_file.write_text(
        "".join(json_dumps(r, ensure_ascii=False) + "\n" for r in kept),
        encoding="utf-8",
    )
    return restored


def quarantine_large_locals_from_backup(
    backup_root: Path, state_dir: Path | None = None
) -> int:
    """Disabled: pulling ≥100MB out of CloudDocs prevents MMCS from uploading."""
    del backup_root, state_dir
    return 0


def _batch_ready_to_finalize(path: Path) -> bool:
    """True when the staged path may move into BACKUP without rewriting bytes."""
    if not path.exists():
        return False
    return not upload_still_local(path)


def heal_locals_via_offload_batch(
    backup_root: Path,
    *,
    state_dir: Path | None = None,
    batch_dir: Path | None = None,
    chunk: int = BATCH_HEAL_CHUNK,
    wait_sec: float = BATCH_HEAL_WAIT_SEC,
    max_bytes: int = QUARANTINE_LOCAL_MIN_BYTES,
    log: Callable[[str], None] | None = None,
) -> int:
    """Stage stuck locals in CloudDocs/_offload_batch, wait, rename into backup (no rewrite)."""
    log_fn = log or _bird_stall_log
    sd = state_dir or DEFAULT_STATE_DIR
    base = backup_root.resolve()
    staging = (batch_dir or OFFLOAD_BATCH_DIR).resolve()
    if not base.is_dir() or chunk <= 0:
        return 0
    staging.mkdir(parents=True, exist_ok=True)
    sized: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIR_NAMES
        ]
        for name in filenames:
            if name.startswith(".") or name.endswith(PARTIAL_TAG):
                continue
            if is_sync_junk(name):
                continue
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if getattr(st, "st_blocks", 1) == 0:
                continue
            pkg = enclosing_package(path)
            target = pkg if pkg is not None else path
            if any(target == p for _, p in sized):
                continue
            if pkg is not None:
                try:
                    size = sum(
                        f.stat().st_size
                        for f in pkg.rglob("*")
                        if f.is_file()
                    )
                except OSError:
                    size = int(st.st_size)
            else:
                size = int(st.st_size)
            if size >= max_bytes:
                continue
            try:
                rel = target.relative_to(base)
            except ValueError:
                continue
            parts = rel.parts
            if len(parts) >= 2:
                vol = parts[0]
                disk_rel = Path(*parts[1:]).as_posix()
                if has_yandex_anchor(vol, disk_rel, size):
                    continue
            sized.append((size, target))
    sized.sort(key=lambda item: item[0])
    promoted = 0
    stamp = int(time.time())
    for index, (_, src) in enumerate(sized[:chunk]):
        try:
            rel = src.relative_to(base)
        except ValueError:
            continue
        batch_dst = staging / f"heal_{stamp}_{index:02d}_{src.name}"
        try:
            if batch_dst.exists():
                if batch_dst.is_dir():
                    shutil.rmtree(batch_dst)
                else:
                    batch_dst.unlink()
            shutil.move(str(src), str(batch_dst))
        except OSError as exc:
            log_fn(f"batch: не перенёс в staging {rel}: {exc}")
            continue
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if _batch_ready_to_finalize(batch_dst):
                break
            time.sleep(4.0)
        if not _batch_ready_to_finalize(batch_dst):
            log_fn(f"batch: таймаут staging, возвращаю {rel}")
            try:
                final_probe = base / rel
                if not final_probe.exists():
                    shutil.move(str(batch_dst), str(final_probe))
            except OSError:
                pass
            continue
        final = base / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            try:
                if final.is_dir():
                    shutil.rmtree(final)
                else:
                    final.unlink()
            except OSError:
                pass
        try:
            shutil.move(str(batch_dst), str(final))
        except OSError as exc:
            log_fn(f"batch: не вернул {rel} в BACKUP: {exc}")
            continue
        if upload_still_local(final):
            log_fn(f"batch: в BACKUP ещё локально {rel}")
            parts = rel.parts
            if len(parts) >= 2:
                ent = FileEntry(
                    volume=parts[0],
                    rel=Path(*parts[1:]).as_posix(),
                    src=final,
                    size=final.stat().st_size,
                )
                move_failed_upload_to_shelf(
                    final,
                    backup_root=base,
                    state_dir=sd,
                    entry=ent,
                    reason="batch-заливка: после возврата в BACKUP всё ещё локально",
                    log=log_fn,
                )
            continue
        promoted += 1
        log_fn(f"batch: залил и вернул {rel}")
    _shelve_offload_batch_leftovers(staging, sd, log_fn)
    return promoted


def _find_skip_dir_clause() -> list[str]:
    names = list(SKIP_DIR_NAMES)
    cmd = ["("]
    for i, name in enumerate(names):
        cmd.extend(["-name", name])
        if i < len(names) - 1:
            cmd.append("-o")
    cmd.extend([")", "-prune"])
    return cmd


def _find_package_prune_clause() -> list[str]:
    suffixes = sorted(PACKAGE_SUFFIXES)
    cmd = ["(", "-type", "d", "("]
    for i, suf in enumerate(suffixes):
        cmd.extend(["-name", f"*{suf}"])
        if i < len(suffixes) - 1:
            cmd.append("-o")
    cmd.extend([")", ")", "-prune"])
    return cmd


def _find_cmd_packages(vol_path: Path) -> list[str]:
    return [
        "find",
        str(vol_path),
        *_find_skip_dir_clause(),
        "-o",
        "(",
        "-type",
        "d",
        "(",
        *[
            part
            for i, suf in enumerate(sorted(PACKAGE_SUFFIXES))
            for part in (
                (["-name", f"*{suf}"] + (["-o"] if i < len(PACKAGE_SUFFIXES) - 1 else []))
            )
        ],
        ")",
        "-print0",
        ")",
        "-prune",
    ]


def _find_files_stat_shell(vol_path: Path) -> str:
    """find + xargs stat: size and path tab-separated (no extra Python stat)."""
    find_args = [
        "find",
        str(vol_path),
        *_find_skip_dir_clause(),
        "-o",
        *_find_package_prune_clause(),
        "-o",
        "-type",
        "f",
        "-print0",
    ]
    find_q = " ".join(shlex.quote(a) for a in find_args)
    stat_fmt = shlex.quote("%z\t%N")
    return f"{find_q} | xargs -0 stat -f {stat_fmt}"


class ScanCancelled(Exception):
    """Сканирование прервано, чтобы открыть окно очистки."""


def _scan_tick(
    *,
    on_tick: Callable[[str, int, int, str], None] | None,
    vol_name: str,
    vol_stats: dict[str, int],
    current_dir: str,
    tick_every_files: int,
    tick_every_sec: float,
    last_tick: float,
    mount_check: Callable[[str, Path], None] | None,
    vol_path: Path,
    last_mount_check: float,
) -> tuple[float, float, bool]:
    now = time.time()
    if mount_check and now - last_mount_check >= 2.0:
        mount_check(vol_name, vol_path)
        last_mount_check = now
    if on_tick and (
        vol_stats["files"] % tick_every_files == 0
        or now - last_tick >= tick_every_sec
    ):
        on_tick(vol_name, vol_stats["files"], vol_stats["bytes"], current_dir)
        last_tick = now
    return last_tick, last_mount_check, False


def _append_scan_file(
    summary: ScanSummary,
    vol_stats: dict[str, int],
    vol_name: str,
    vol_path: Path,
    src: Path,
    size: int,
    *,
    package: bool = False,
) -> None:
    rel = str(src.relative_to(vol_path))
    summary.files.append(
        FileEntry(
            volume=vol_name,
            rel=rel,
            src=src,
            size=size,
            package=package,
        )
    )
    vol_stats["files"] += 1
    vol_stats["bytes"] += size


def _scan_packages_on_volume(
    vol_name: str,
    vol_path: Path,
    summary: ScanSummary,
    vol_stats: dict[str, int],
    *,
    on_tick: Callable[[str, int, int, str], None] | None,
    tick_every_files: int,
    tick_every_sec: float,
    mount_check: Callable[[str, Path], None] | None,
    stop: Callable[[], bool] | None,
    last_tick: float,
) -> tuple[float, bool]:
    proc = subprocess.Popen(
        _find_cmd_packages(vol_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    buf = b""
    last_mount_check = 0.0
    current_dir = str(vol_path)
    volume_lost = False

    def halt() -> None:
        proc.kill()
        proc.wait()
        raise ScanCancelled()

    while True:
        if stop is not None and stop():
            halt()
        chunk = proc.stdout.read(1 << 20)
        if not chunk:
            break
        buf += chunk
        while b"\0" in buf:
            if stop is not None and stop():
                halt()
            raw, buf = buf.split(b"\0", 1)
            if not raw:
                continue
            src = Path(raw.decode("utf-8", "surrogateescape"))
            if not is_package_dir(src):
                summary.skipped_other += 1
                continue
            current_dir = str(src)
            try:
                size = package_size_bytes(src)
            except OSError:
                summary.skipped_other += 1
                continue
            _append_scan_file(
                summary, vol_stats, vol_name, vol_path, src, size, package=True
            )
            try:
                last_tick, last_mount_check, _ = _scan_tick(
                    on_tick=on_tick,
                    vol_name=vol_name,
                    vol_stats=vol_stats,
                    current_dir=current_dir,
                    tick_every_files=tick_every_files,
                    tick_every_sec=tick_every_sec,
                    last_tick=last_tick,
                    mount_check=mount_check,
                    vol_path=vol_path,
                    last_mount_check=last_mount_check,
                )
            except OSError:
                volume_lost = True
                break
    code = proc.wait()
    if volume_lost:
        return last_tick, True
    if code != 0 and vol_stats["files"] == 0:
        pass
    return last_tick, False


def _scan_files_on_volume(
    vol_name: str,
    vol_path: Path,
    summary: ScanSummary,
    vol_stats: dict[str, int],
    *,
    on_tick: Callable[[str, int, int, str], None] | None,
    tick_every_files: int,
    tick_every_sec: float,
    mount_check: Callable[[str, Path], None] | None,
    stop: Callable[[], bool] | None,
    last_tick: float,
) -> tuple[float, bool]:
    proc = subprocess.Popen(
        _find_files_stat_shell(vol_path),
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    line_buf = ""
    last_mount_check = 0.0
    current_dir = str(vol_path)
    volume_lost = False

    def halt() -> None:
        proc.kill()
        proc.wait()
        raise ScanCancelled()

    def ingest_line(line: str) -> None:
        nonlocal last_tick, last_mount_check, current_dir, volume_lost
        if not line.strip():
            return
        try:
            size_s, path_s = line.split("\t", 1)
            size = int(size_s)
        except (ValueError, IndexError):
            summary.skipped_other += 1
            return
        src = Path(path_s)
        current_dir = str(src.parent)
        fname = src.name
        if should_skip_name(fname, is_dir=False):
            return
        if is_sync_junk(fname, size):
            return
        _append_scan_file(
            summary,
            vol_stats,
            vol_name,
            vol_path,
            src,
            size,
            package=False,
        )
        try:
            last_tick, last_mount_check, _ = _scan_tick(
                on_tick=on_tick,
                vol_name=vol_name,
                vol_stats=vol_stats,
                current_dir=current_dir,
                tick_every_files=tick_every_files,
                tick_every_sec=tick_every_sec,
                last_tick=last_tick,
                mount_check=mount_check,
                vol_path=vol_path,
                last_mount_check=last_mount_check,
            )
        except OSError:
            volume_lost = True

    while True:
        if stop is not None and stop():
            halt()
        chunk = proc.stdout.read(1 << 20)
        if not chunk:
            break
        line_buf += chunk.decode("utf-8", "surrogateescape")
        while "\n" in line_buf:
            line, line_buf = line_buf.split("\n", 1)
            ingest_line(line)
            if volume_lost:
                break
        if volume_lost:
            break
    if volume_lost:
        proc.kill()
        proc.wait()
        return last_tick, True
    if line_buf.strip():
        ingest_line(line_buf)
    code = proc.wait()
    if code != 0 and vol_stats["files"] == 0:
        pass
    return last_tick, False


def scan_volumes_find(
    volumes: tuple[tuple[str, Path], ...] = VOLUMES,
    *,
    on_volume_start: Callable[[str], None] | None = None,
    on_tick: Callable[[str, int, int, str], None] | None = None,
    tick_every_files: int = SCAN_TICK_EVERY_FILES,
    tick_every_sec: float = SCAN_TICK_EVERY_SEC,
    mount_check: Callable[[str, Path], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> ScanSummary:
    summary = ScanSummary()
    for vol_name, vol_path in volumes:
        vol_stats = {"files": 0, "bytes": 0, "missing": 0}
        if not vol_path.is_dir() or not os.path.ismount(vol_path):
            vol_stats["missing"] = 1
            summary.volumes[vol_name] = vol_stats
            if on_volume_start:
                on_volume_start(vol_name)
            continue
        if on_volume_start:
            on_volume_start(vol_name)
        last_tick = 0.0
        last_tick, lost = _scan_packages_on_volume(
            vol_name,
            vol_path,
            summary,
            vol_stats,
            on_tick=on_tick,
            tick_every_files=tick_every_files,
            tick_every_sec=tick_every_sec,
            mount_check=mount_check,
            stop=stop,
            last_tick=last_tick,
        )
        if lost:
            vol_stats["missing"] = 1
            summary.volumes[vol_name] = vol_stats
            continue
        last_tick, lost = _scan_files_on_volume(
            vol_name,
            vol_path,
            summary,
            vol_stats,
            on_tick=on_tick,
            tick_every_files=tick_every_files,
            tick_every_sec=tick_every_sec,
            mount_check=mount_check,
            stop=stop,
            last_tick=last_tick,
        )
        if lost:
            vol_stats["missing"] = 1
        summary.volumes[vol_name] = vol_stats
    summary.files.sort(key=lambda e: (e.volume, e.rel))
    return summary


def scan_volumes(
    volumes: tuple[tuple[str, Path], ...] = VOLUMES,
    **kwargs: Any,
) -> ScanSummary:
    try:
        return scan_volumes_find(volumes, **kwargs)
    except OSError:
        return scan_volumes_walk(volumes, **kwargs)


def scan_volumes_walk(
    volumes: tuple[tuple[str, Path], ...] = VOLUMES,
    *,
    on_volume_start: Callable[[str], None] | None = None,
    on_tick: Callable[[str, int, int, str], None] | None = None,
    tick_every_files: int = SCAN_TICK_EVERY_FILES,
    tick_every_sec: float = SCAN_TICK_EVERY_SEC,
    mount_check: Callable[[str, Path], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> ScanSummary:
    summary = ScanSummary()
    last_tick = 0.0
    for vol_name, vol_path in volumes:
        if stop is not None and stop():
            raise ScanCancelled()
        vol_stats = {"files": 0, "bytes": 0, "missing": 0}
        if not vol_path.is_dir() or not os.path.ismount(vol_path):
            vol_stats["missing"] = 1
            summary.volumes[vol_name] = vol_stats
            if on_volume_start:
                on_volume_start(vol_name)
            continue
        if on_volume_start:
            on_volume_start(vol_name)
        last_mount_check = 0.0
        for dirpath, dirnames, filenames in os.walk(vol_path, topdown=True):
            if stop is not None and stop():
                raise ScanCancelled()
            kept_dirs: list[str] = []
            for d in dirnames:
                if should_skip_name(d, is_dir=True):
                    continue
                child = Path(dirpath) / d
                if is_package_dir(child):
                    try:
                        size = package_size_bytes(child)
                    except OSError:
                        summary.skipped_other += 1
                    else:
                        _append_scan_file(
                            summary,
                            vol_stats,
                            vol_name,
                            vol_path,
                            child,
                            size,
                            package=True,
                        )
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            now = time.time()
            if mount_check and now - last_mount_check >= 2.0:
                try:
                    mount_check(vol_name, vol_path)
                except OSError:
                    vol_stats["missing"] = 1
                    break
                last_mount_check = now
            if on_tick and now - last_tick >= tick_every_sec:
                on_tick(vol_name, vol_stats["files"], vol_stats["bytes"], dirpath)
                last_tick = now
            for fname in filenames:
                if should_skip_name(fname, is_dir=False):
                    continue
                src = Path(dirpath) / fname
                try:
                    if src.is_symlink():
                        summary.skipped_symlinks += 1
                        continue
                    st = src.stat()
                except OSError:
                    summary.skipped_other += 1
                    continue
                if not st.st_mode & 0o100000:
                    summary.skipped_other += 1
                    continue
                if is_sync_junk(fname, st.st_size):
                    summary.skipped_other += 1
                    continue
                _append_scan_file(
                    summary,
                    vol_stats,
                    vol_name,
                    vol_path,
                    src,
                    st.st_size,
                    package=False,
                )
                if on_tick:
                    now = time.time()
                    if vol_stats["files"] % tick_every_files == 0 or (
                        now - last_tick >= tick_every_sec
                    ):
                        on_tick(
                            vol_name,
                            vol_stats["files"],
                            vol_stats["bytes"],
                            dirpath,
                        )
                        last_tick = now
        summary.volumes[vol_name] = vol_stats
    summary.files.sort(key=lambda e: (e.volume, e.rel))
    return summary


def load_manifest(path: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = row.get("key") or f"{row.get('volume')}:{row.get('rel')}"
        out[str(key)] = row
    return out


def append_manifest(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json_dumps(row, ensure_ascii=False) + "\n")


def load_status_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def copy_job_active(st: dict[str, Any]) -> bool:
    phase = str(st.get("phase") or "")
    if phase in COPY_JOB_ACTIVE_PHASES:
        return True
    if phase == "paused":
        pr = st.get("progress") or {}
        total = int(pr.get("bytes_total") or 0)
        done = int(pr.get("bytes_done") or 0)
        return total > 0 and done < total
    return False


def demote_false_guaranteed(
    backup_root: Path,
    manifest_path: Path,
    manifest: dict[str, dict[str, Any]],
) -> int:
    """Manifest stage guaranteed while file still local — rewind to copied for upload."""
    fixed = 0
    for key, row in list(manifest.items()):
        if str(row.get("stage")) != "guaranteed":
            continue
        if ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        size = int(row.get("size") or 0)
        if has_yandex_anchor(vol, rel, size):
            continue
        ent = entry_from_key(key, size)
        if ent is None:
            continue
        path = locate_dest(ent, backup_root)
        if not path.is_file() or not has_local_bytes(path):
            continue
        nr = dict(row)
        nr["stage"] = "copied"
        nr.pop("guaranteed_at", None)
        append_manifest(manifest_path, nr)
        manifest[key] = nr
        fixed += 1
    return fixed


def promote_yandex_anchored(
    state_dir: Path,
    backup_root: Path,
    manifest_path: Path,
    manifest: dict[str, dict[str, Any]],
) -> int:
    """Yandex size anchor → guaranteed; drop BACKUP/shelf/quarantine copies."""
    fixed = 0
    for key, row in list(manifest.items()):
        stage = str(row.get("stage") or "")
        if not row.get("sha256") or ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        size = int(row.get("size") or 0)
        if not has_yandex_anchor(vol, rel, size):
            continue
        ent = entry_from_key(key, size)
        if ent is None:
            continue
        drop_mac_copies_outside_yandex(vol, rel, backup_root, size=size)
        remove_upload_failure_key(state_dir, vol, rel)
        if stage == "guaranteed":
            continue
        before = stage
        promote_manifest_stage(
            manifest_path,
            ent,
            "guaranteed",
            manifest,
            backup_root=backup_root,
        )
        after = str((manifest.get(key) or {}).get("stage") or "")
        if after == "guaranteed" and before != "guaranteed":
            fixed += 1
    return fixed


def promote_evicted_junk_copied(
    backup_root: Path,
    manifest_path: Path,
    manifest: dict[str, dict[str, Any]],
) -> int:
    """Copied rows with no BACKUP file left — Office locks, Thumbs.db, temps."""
    fixed = 0
    backup_root = backup_root.resolve()
    for key, row in list(manifest.items()):
        if str(row.get("stage") or "") != "copied":
            continue
        if not row.get("sha256") or ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        size = int(row.get("size") or 0)
        if has_yandex_anchor(vol, rel, size):
            continue
        dest = backup_root / vol / rel
        if dest.exists():
            continue
        name = Path(rel).name
        if not (should_skip_name(name, is_dir=False) or is_sync_junk(name, size)):
            continue
        ent = entry_from_key(key, size)
        if ent is None:
            continue
        before = "copied"
        promote_manifest_stage(
            manifest_path,
            ent,
            "guaranteed",
            manifest,
            backup_root=backup_root,
        )
        after = str((manifest.get(key) or {}).get("stage") or "")
        if after == "guaranteed" and before != "guaranteed":
            fixed += 1
    return fixed


def promote_settled_copied(
    backup_root: Path,
    manifest_path: Path,
    manifest: dict[str, dict[str, Any]],
) -> int:
    """Manifest still copied/uploaded while BACKUP dest is upload-settled → guaranteed."""
    backup_root = backup_root.resolve()
    present, _partials = index_backup(backup_root)
    fixed = 0
    for key, row in list(manifest.items()):
        stage = str(row.get("stage") or "")
        if stage not in ("copied", "uploaded"):
            continue
        if not row.get("sha256") or ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        ent = entry_from_key(key, int(row.get("size") or 0))
        if ent is None:
            continue
        path = present.get(disk_rel_key(vol, rel))
        if path is None:
            path = locate_dest(ent, backup_root)
        if not path.exists():
            path = backup_root / vol / rel
        if not path.exists():
            continue
        if not upload_settled(path):
            continue
        before = str((manifest.get(key) or {}).get("stage") or "")
        promote_manifest_stage(
            manifest_path,
            ent,
            "guaranteed",
            manifest,
            backup_root=backup_root,
        )
        after = str((manifest.get(key) or {}).get("stage") or "")
        if after == "guaranteed" and before != "guaranteed":
            fixed += 1
    return fixed


def promote_manifest_stage(
    manifest_path: Path,
    entry: FileEntry,
    stage: str,
    manifest: dict[str, dict[str, Any]],
    *,
    backup_root: Path | None = None,
) -> None:
    row = dict(manifest.get(entry.key) or {})
    if not row.get("sha256"):
        return
    if stage == "guaranteed":
        root = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
        dest = root / entry.volume / entry.rel
        if dest.exists() and not upload_settled(dest):
            return
    if STAGE_RANK.get(str(row.get("stage")), 0) >= STAGE_RANK[stage]:
        return
    row["key"] = entry.key
    row["volume"] = entry.volume
    row["rel"] = entry.rel
    row["size"] = row.get("size", entry.size)
    row["stage"] = stage
    stamp = utc_now()
    if stage == "uploaded":
        row["uploaded_at"] = stamp
    elif stage == "guaranteed":
        row["guaranteed_at"] = stamp
    append_manifest(manifest_path, row)
    manifest[entry.key] = row


def entry_from_key(key: str, size: int = 0) -> FileEntry | None:
    if ":" not in key:
        return None
    volume, rel = key.split(":", 1)
    root = dict(VOLUMES).get(volume)
    if not root:
        return None
    return FileEntry(volume=volume, rel=rel, src=root / rel, size=size)


def collect_material_upload_paths(
    backup_root: Path,
    manifest: dict[str, dict[str, Any]],
) -> list[Path]:
    present, partials = index_backup(backup_root)
    paths: list[Path] = []
    seen: set[str] = set()
    manifest_keys: set[str] = set(manifest)
    for disk_key in present:
        if ":" not in disk_key:
            continue
        vol, disk_rel = disk_key.split(":", 1)
        mk = resolve_manifest_key(vol, disk_rel, manifest)
        if mk:
            manifest_keys.add(mk)
    for key in manifest_keys:
        volume, src_rel = key.split(":", 1)
        disk_key = disk_rel_key(volume, src_rel)
        path = present.get(disk_key)
        if path is None:
            continue
        row = manifest.get(key)
        if row is None:
            continue
        if is_sync_junk(path.name):
            continue
        try:
            size = int(row.get("size") or path.stat().st_size)
        except OSError:
            continue
        if has_yandex_anchor(volume, src_rel, size):
            continue
        try:
            exists, dataless, _partial = dest_observation(path)
        except OSError:
            continue
        if not exists or dataless or not has_local_bytes(path):
            continue
        code = classify_stage(
            row,
            exists=exists,
            dataless=dataless,
            partial=disk_key in partials,
        )
        if code == "g" and not has_local_bytes(path):
            continue
        pkg = enclosing_package(path)
        target = pkg if pkg is not None else path
        marker = str(target)
        if marker in seen:
            continue
        seen.add(marker)
        paths.append(target)
    paths.sort(key=_material_size, reverse=True)
    return paths


UPLOAD_FAILED_LOG = "upload_failed.jsonl"
PATH_ALIASES_LOG = "path_aliases.jsonl"
STORAGE_LOCATIONS_LOG = "storage_locations.jsonl"
YANDEX_KDATA_ROOT = (
    Path.home() / "Yandex.Disk.localized" / "BACKUP" / "k-data"
)


def load_storage_locations(path: Path) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        key = str(row.get("key") or "")
        if key:
            latest[key] = row
    return latest


def yandex_kdata_path(volume: str, rel: str) -> Path:
    return YANDEX_KDATA_ROOT / volume / rel


def record_storage_location(
    state_dir: Path,
    *,
    key: str,
    store: str,
    path: str,
    size: int,
    note: str = "",
) -> None:
    if ":" not in key:
        return
    volume, rel = key.split(":", 1)
    append_manifest(
        state_dir / STORAGE_LOCATIONS_LOG,
        {
            "time": utc_now(),
            "key": key,
            "volume": volume,
            "rel": rel,
            "store": store,
            "path": path,
            "size": size,
            "note": note,
            "restore_to_ssd": f"/Volumes/{volume}/{rel}",
        },
    )


YANDEX_MIRROR_HEADROOM_BYTES = 512 * 1024 * 1024
YANDEX_MIRROR_STAGING_DIR = DEFAULT_ICLOUD_CACHE_DIR / "yandex_mirror_staging"
YANDEX_MIRROR_MANIFEST_LOG = "yandex_kdata_manifest.jsonl"


def yandex_mirror_enabled() -> bool:
    return os.environ.get("ICLOUD_OFFLOAD_YANDEX_MIRROR", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _copy_tree_to_yandex_dest(src: Path, dest: Path) -> None:
    if dest.exists():
        _rmtree_safe(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    YANDEX_MIRROR_STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staging = YANDEX_MIRROR_STAGING_DIR / f"{abs(hash(str(dest))) & 0xFFFFFFFFFFFFFFF:x}.tree"
    _rmtree_safe(staging)
    shutil.copytree(src, staging, symlinks=True)
    staging.rename(dest)


def _copy_file_to_yandex_dest(src: Path, dest: Path, *, expected_size: int) -> None:
    """Stage outside Yandex sync folder — клиент иначе сносит .part при copy2."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    YANDEX_MIRROR_STAGING_DIR.mkdir(parents=True, exist_ok=True)
    tmp = YANDEX_MIRROR_STAGING_DIR / f"{abs(hash(str(dest))) & 0xFFFFFFFFFFFFFFF:x}.part"
    tmp.unlink(missing_ok=True)
    with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
        shutil.copyfileobj(fsrc, fdst, length=8 * 1024 * 1024)
    if tmp.stat().st_size != expected_size:
        tmp.unlink(missing_ok=True)
        raise ValueError("size mismatch after staging copy")
    partial_on_dest = dest.with_suffix(dest.suffix + ".part")
    partial_on_dest.unlink(missing_ok=True)
    os.replace(tmp, partial_on_dest)
    partial_on_dest.replace(dest)


def yandex_dest_path(
    volume: str,
    rel: str,
    *,
    dest_root: Path | None = None,
) -> Path:
    root = (dest_root or YANDEX_KDATA_ROOT).resolve()
    return root / volume / rel


def _yandex_dest_path_candidates(
    volume: str,
    rel: str,
    *,
    dest_root: Path | None = None,
) -> list[Path]:
    """SSD rel may contain &/+; Yandex and iCloud use inventory_cloud_relpath."""
    root = (dest_root or YANDEX_KDATA_ROOT).resolve()
    out: list[Path] = []
    seen: set[str] = set()
    for r in (rel, inventory_cloud_relpath(rel)):
        if r in seen:
            continue
        seen.add(r)
        out.append(root / volume / r)
    return out


def _yandex_path_is_anchor(path: Path, size: int) -> bool:
    try:
        if path.is_file():
            st = path.stat().st_size
            return size <= 0 or st == size
        if path.is_dir() and enclosing_package(path) is not None:
            return size > 0
    except OSError:
        return False
    return False


def has_yandex_anchor(
    volume: str,
    rel: str,
    size: int,
    *,
    dest_root: Path | None = None,
) -> bool:
    for dest in _yandex_dest_path_candidates(volume, rel, dest_root=dest_root):
        if _yandex_path_is_anchor(dest, size):
            return True
    return False


def record_path_alias(state_dir: Path, volume: str, ssd_rel: str, cloud_rel: str) -> None:
    if not cloud_rel or cloud_rel == ssd_rel:
        return
    key = f"{volume}:{ssd_rel}"
    path = state_dir / PATH_ALIASES_LOG
    row = {
        "key": key,
        "volume": volume,
        "ssd_rel": ssd_rel,
        "cloud_rel": cloud_rel,
        "recorded_at": utc_now(),
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json_dumps(row, ensure_ascii=False) + "\n")


def load_path_aliases(path: Path) -> dict[str, str]:
    latest: dict[str, str] = {}
    if not path.is_file():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = str(row.get("key") or "")
        cloud = str(row.get("cloud_rel") or "")
        if key and cloud:
            latest[key] = cloud
    return latest


def remove_upload_failure_key(state_dir: Path, volume: str, rel: str) -> bool:
    """Drop confirmed-failure skip so copy can retry (e.g. printer bundles)."""
    fail_path = state_dir / UPLOAD_FAILED_LOG
    if not fail_path.is_file():
        return False
    target = f"{volume}:{rel}"
    kept: list[str] = []
    removed = False
    for line in fail_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        key = f"{rec.get('volume')}:{rec.get('rel')}"
        if key == target:
            removed = True
            continue
        kept.append(line)
    if removed:
        fail_path.write_text(
            ("\n".join(kept) + "\n") if kept else "", encoding="utf-8"
        )
    return removed


def upload_failure_keys(state_dir: Path) -> set[str]:
    keys: set[str] = set()
    fail_path = state_dir / UPLOAD_FAILED_LOG
    if not fail_path.is_file():
        return keys
    for line in fail_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        volume = str(rec.get("volume") or "")
        rel = str(rec.get("rel") or "")
        if volume and rel:
            keys.add(f"{volume}:{rel}")
    return keys


def drop_mac_copies_outside_yandex(
    volume: str,
    rel: str,
    backup_root: Path,
    *,
    size: int = 0,
) -> None:
    """Remove BACKUP / shelf / quarantine copies after a Yandex anchor (Kingston untouched)."""
    cloud_rel = inventory_cloud_relpath(rel)
    for path in (
        backup_root / volume / Path(cloud_rel),
        UPLOAD_SHELF_DIR / volume / Path(cloud_rel),
        UPLOAD_SHELF_DIR / volume / rel,
        QUARANTINE_LOCAL_DIR / volume / Path(cloud_rel),
        QUARANTINE_LOCAL_DIR / volume / rel,
    ):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.is_file():
                path.unlink(missing_ok=True)
        except OSError:
            pass


def skip_backup_copy_after_upload_failure(
    state_dir: Path,
    entry: FileEntry,
    backup_root: Path,
    manifest: dict[str, dict[str, Any]],
) -> bool:
    """Do not copy again into BACKUP_V2 when anchored or iCloud already gave up on this key."""
    del backup_root, manifest
    if has_yandex_anchor(entry.volume, entry.rel, entry.size):
        return True
    return entry.key in upload_failure_keys(state_dir)


def yandex_mirror_pick_source(
    volume: str,
    rel: str,
    size: int,
    *,
    hint: str | None = None,
    backup_root: Path | None = None,
) -> Path | None:
    """SSD → upload_shelf → quarantine → BACKUP_V2 for failed-iCloud backlog."""
    root_backup = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
    vol_roots = dict(VOLUMES)
    if hint:
        p = Path(hint)
        try:
            if p.is_file() and (size <= 0 or p.stat().st_size == size):
                return p
            if p.is_dir():
                pkg = enclosing_package(p)
                if pkg is not None and pkg == p:
                    return p
        except OSError:
            pass
    for root in (
        vol_roots.get(volume),
        UPLOAD_SHELF_DIR / volume,
        QUARANTINE_LOCAL_DIR / volume,
        root_backup / volume,
    ):
        if root is None:
            continue
        p = root / rel
        try:
            if not p.is_file():
                continue
            if size > 0 and p.stat().st_size != size:
                continue
            return p
        except OSError:
            continue
    return None


def mirror_failed_upload_to_yandex(
    state_dir: Path,
    item: dict[str, Any],
    *,
    dry_run: bool = False,
    dest_root: Path | None = None,
    backup_root: Path | None = None,
) -> str:
    """Copy one upload-failure row to Yandex; update storage_locations for the file map."""
    volume = str(item.get("volume") or "")
    rel = str(item.get("rel") or "")
    if not volume or not rel:
        return "bad_entry"
    size = int(item.get("size") or 0)
    hint = str(item.get("where") or item.get("path") or "") or None
    dest_root = (dest_root or YANDEX_KDATA_ROOT).resolve()
    dest_candidates = _yandex_dest_path_candidates(volume, rel, dest_root=dest_root)
    key = f"{volume}:{rel}"
    note = str(item.get("reason") or "icloud upload not verified")
    br = (backup_root or DEFAULT_BACKUP_ROOT).resolve()

    for dest in dest_candidates:
        if not _yandex_path_is_anchor(dest, size):
            continue
        try:
            if dest.is_file() and size <= 0:
                size = dest.stat().st_size
        except OSError:
            continue
        if not dry_run:
            record_storage_location(
                state_dir,
                key=key,
                store="yandex",
                path=str(dest),
                size=size,
                note=note,
            )
            drop_mac_copies_outside_yandex(volume, rel, br, size=size)
        return "skipped_exists"
    src = yandex_mirror_pick_source(
        volume, rel, size, hint=hint, backup_root=backup_root
    )
    if src is None:
        return "no_source"
    if size <= 0:
        try:
            size = src.stat().st_size
        except OSError:
            return "no_source"
    if dry_run:
        return "would_copy"
    free = shutil.disk_usage(dest_root).free
    need = size + YANDEX_MIRROR_HEADROOM_BYTES
    if free < need:
        return f"no_space_need_{size}_free_{free}"
    dest = dest_candidates[-1]
    try:
        if src.is_dir():
            _copy_tree_to_yandex_dest(src, dest)
        else:
            _copy_file_to_yandex_dest(src, dest, expected_size=size)
    except (OSError, ValueError):
        return "size_mismatch_after_copy"
    record_storage_location(
        state_dir,
        key=key,
        store="yandex",
        path=str(dest),
        size=size,
        note=note,
    )
    drop_mac_copies_outside_yandex(volume, rel, br, size=size)
    return "copied"


LOCAL_QUEUE_YANDEX_NOTE = "остаток очереди локальной папки (разовый якорь Яндекса)"


def build_local_queue_remainder_items(
    backup_root: Path,
    manifest: dict[str, dict[str, Any]],
    *,
    min_bytes: int = 0,
    include_guaranteed: bool = False,
) -> list[dict[str, Any]]:
    """Material queue in BACKUP (local bytes) — candidates for Yandex anchor."""
    br = backup_root.resolve()
    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    floor = max(0, int(min_bytes))
    for path in collect_material_upload_paths(br, manifest):
        ent = entry_for_backup_path(br, path, manifest)
        if ent is None:
            continue
        key = ent.key
        if key in seen_keys:
            continue
        row = manifest.get(key) or {}
        if not row.get("sha256"):
            continue
        if str(row.get("stage") or "") == "guaranteed" and not include_guaranteed:
            continue
        if floor and ent.size < floor:
            continue
        if has_yandex_anchor(ent.volume, ent.rel, ent.size):
            continue
        seen_keys.add(key)
        where = str(path)
        items.append(
            {
                "key": key,
                "volume": ent.volume,
                "rel": ent.rel,
                "size": ent.size,
                "reason": LOCAL_QUEUE_YANDEX_NOTE,
                "where": where,
                "path": where,
            }
        )
    return items


def build_local_queue_remainder_items_from_keys(
    backup_root: Path,
    manifest: dict[str, dict[str, Any]],
    keys: Iterable[str],
    *,
    min_bytes: int = 0,
    include_guaranteed: bool = False,
) -> list[dict[str, Any]]:
    """Build remainder items from volume:rel keys — no BACKUP walk."""
    br = backup_root.resolve()
    floor = max(0, int(min_bytes))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in keys:
        key = str(raw or "").strip()
        if not key or ":" not in key or key in seen:
            continue
        seen.add(key)
        volume, rel = key.split(":", 1)
        row = manifest.get(key) or {}
        size = int(row.get("size") or 0)
        if str(row.get("stage") or "") == "guaranteed" and not include_guaranteed:
            continue
        if has_yandex_anchor(volume, rel, size):
            continue
        hint = str(br / volume / Path(rel))
        src = yandex_mirror_pick_source(
            volume, rel, size, hint=hint, backup_root=br
        )
        if src is None:
            continue
        if size <= 0:
            try:
                size = src.stat().st_size
            except OSError:
                continue
        if floor and size < floor:
            continue
        if not row.get("sha256"):
            continue
        items.append(
            {
                "key": key,
                "volume": volume,
                "rel": rel,
                "size": size,
                "reason": LOCAL_QUEUE_YANDEX_NOTE,
                "where": str(src),
                "path": str(src),
            }
        )
    return items


def run_yandex_mirror_local_queue_remainder(
    state_dir: Path | None = None,
    backup_root: Path | None = None,
    *,
    dry_run: bool = False,
    stop_on_no_space: bool = True,
    dest_root: Path | None = None,
    min_bytes: int = 0,
    include_guaranteed: bool = False,
    keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    """One-shot: mirror material queue tail to Yandex; no iCloud link required."""
    sd = (state_dir or DEFAULT_STATE_DIR).resolve()
    br = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
    dest = (dest_root or YANDEX_KDATA_ROOT).resolve()
    manifest = load_manifest(sd / "manifest.jsonl")
    if keys:
        items = build_local_queue_remainder_items_from_keys(
            br,
            manifest,
            keys,
            min_bytes=min_bytes,
            include_guaranteed=include_guaranteed,
        )
    else:
        items = build_local_queue_remainder_items(
            br,
            manifest,
            min_bytes=min_bytes,
            include_guaranteed=include_guaranteed,
        )
    log_path = sd / YANDEX_MIRROR_MANIFEST_LOG
    copied = skipped = failed = 0
    rows: list[dict[str, Any]] = []
    planned_bytes = sum(int(i.get("size") or 0) for i in items)
    for item in sorted(items, key=lambda r: int(r.get("size") or 0)):
        key = str(item.get("key") or f"{item.get('volume')}:{item.get('rel')}")
        status = mirror_failed_upload_to_yandex(
            sd, item, dry_run=dry_run, dest_root=dest, backup_root=br
        )
        row = {
            "time": utc_now(),
            "key": key,
            "status": status,
            "size": item.get("size"),
            "reason": item.get("reason"),
            "src": item.get("path") or item.get("where"),
            "mode": "local_queue",
        }
        rows.append(row)
        if status in ("copied", "would_copy"):
            copied += 1
        elif status == "skipped_exists":
            skipped += 1
        else:
            failed += 1
            if stop_on_no_space and str(status).startswith("no_space"):
                break
        if (
            not dry_run
            and status in ("copied", "skipped_exists")
            and item.get("volume")
            and item.get("rel")
        ):
            record_upload_failure(
                sd,
                FileEntry(
                    volume=str(item.get("volume") or ""),
                    rel=str(item.get("rel") or ""),
                    src=Path(str(item.get("path") or item.get("where") or "/dev/null")),
                    size=int(item.get("size") or 0),
                ),
                str(item.get("reason") or LOCAL_QUEUE_YANDEX_NOTE),
                where=str(item.get("where") or ""),
            )
    if not dry_run:
        for row in rows:
            append_manifest(log_path, row)
    return {
        "dest_root": str(dest),
        "planned_files": len(items),
        "planned_bytes": planned_bytes,
        "copied": copied,
        "skipped_exists": skipped,
        "failed": failed,
        "rows": rows,
        "manifest_log": str(log_path),
        "dry_run": dry_run,
        "mode": "local_queue",
    }


def run_yandex_mirror_for_failed_uploads(
    state_dir: Path | None = None,
    backup_root: Path | None = None,
    *,
    dry_run: bool = False,
    stop_on_no_space: bool = True,
    dest_root: Path | None = None,
) -> dict[str, Any]:
    """Queue from upload_failed / shelf / quarantine; skip files already guaranteed in iCloud."""
    sd = (state_dir or DEFAULT_STATE_DIR).resolve()
    br = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
    dest = (dest_root or YANDEX_KDATA_ROOT).resolve()
    payload = build_upload_failures_payload(sd, br)
    items = list(payload.get("items") or [])
    log_path = sd / YANDEX_MIRROR_MANIFEST_LOG
    link_ok, _link_detail = icloud_reachable(timeout=3.0)
    copied = skipped = failed = 0
    rows: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda r: int(r.get("size") or 0)):
        key = str(item.get("key") or f"{item.get('volume')}:{item.get('rel')}")
        volume = str(item.get("volume") or "")
        rel = str(item.get("rel") or "")
        size = int(item.get("size") or 0)
        if not link_ok and volume and rel:
            if not has_yandex_anchor(volume, rel, size, dest_root=dest):
                continue
        status = mirror_failed_upload_to_yandex(
            sd, item, dry_run=dry_run, dest_root=dest, backup_root=br
        )
        row = {
            "time": utc_now(),
            "key": key,
            "status": status,
            "size": item.get("size"),
            "reason": item.get("reason"),
            "src": item.get("path") or item.get("where"),
        }
        rows.append(row)
        if status == "copied" or status == "would_copy":
            copied += 1
        elif status == "skipped_exists":
            skipped += 1
        else:
            failed += 1
            if stop_on_no_space and str(status).startswith("no_space"):
                break
    if not dry_run:
        for row in rows:
            append_manifest(log_path, row)
    return {
        "dest_root": str(dest),
        "planned_files": len(items),
        "planned_bytes": int(payload.get("bytes") or 0),
        "copied": copied,
        "skipped_exists": skipped,
        "failed": failed,
        "rows": rows,
        "manifest_log": str(log_path),
        "dry_run": dry_run,
    }


def try_mirror_failed_upload_to_yandex(
    state_dir: Path,
    entry: FileEntry,
    reason: str,
    *,
    where: str = "",
    backup_root: Path | None = None,
    log: Callable[[str], None] | None = None,
) -> str:
    """After iCloud upload could not be confirmed — copy bytes to Yandex BACKUP/k-data."""
    log_fn = log or (lambda _msg: None)
    if not yandex_mirror_enabled():
        return "disabled"
    item = {
        "volume": entry.volume,
        "rel": entry.rel,
        "size": entry.size,
        "reason": reason,
        "where": where,
    }
    status = mirror_failed_upload_to_yandex(
        state_dir,
        item,
        backup_root=backup_root,
    )
    append_manifest(
        state_dir / YANDEX_MIRROR_MANIFEST_LOG,
        {
            "time": utc_now(),
            "key": entry.key,
            "status": status,
            "size": entry.size,
            "reason": reason,
            "src": where,
        },
    )
    log_fn(f"yandex: {status} {entry.volume}/{entry.rel}")
    if str(status).startswith("no_space"):
        log_fn(
            "yandex: не хватило места на диске Mac — позже "
            "python3 scripts/icloud_yandex_mirror.py"
        )
    return status


def record_upload_failure(
    state_dir: Path,
    entry: FileEntry,
    reason: str,
    *,
    where: str = "",
) -> None:
    append_manifest(
        state_dir / UPLOAD_FAILED_LOG,
        {
            "time": utc_now(),
            "volume": entry.volume,
            "rel": entry.rel,
            "size": entry.size,
            "reason": reason,
            "where": where,
        },
    )


def entry_for_backup_path(
    backup_root: Path,
    path: Path,
    manifest: dict[str, dict[str, Any]],
) -> FileEntry | None:
    try:
        rel = path.relative_to(backup_root)
    except ValueError:
        return None
    if len(rel.parts) < 2:
        return None
    volume = rel.parts[0]
    disk_rel = Path(*rel.parts[1:]).as_posix()
    key = resolve_manifest_key(volume, disk_rel, manifest) or f"{volume}:{disk_rel}"
    row = manifest.get(key) or {}
    try:
        size = int(row.get("size") or path.stat().st_size)
    except OSError:
        size = int(row.get("size") or 0)
    return entry_from_key(key, size)


def build_upload_failures_payload(
    state_dir: Path,
    backup_root: Path,
) -> dict[str, Any]:
    """Files that did not reach iCloud (log + quarantine), minus those now guaranteed."""
    sd = state_dir.resolve()
    backup_root = backup_root.resolve()
    by_key: dict[str, dict[str, Any]] = {}

    def ingest(
        volume: str,
        rel: str,
        size: int,
        reason: str,
        *,
        where: str = "",
        time: str = "",
    ) -> None:
        if not volume or not rel:
            return
        key = f"{volume}:{rel}"
        by_key[key] = {
            "key": key,
            "volume": volume,
            "rel": rel,
            "size": int(size or 0),
            "reason": reason,
            "where": where,
            "time": time,
        }

    qlog = QUARANTINE_LOCAL_DIR / "quarantine.jsonl"
    if qlog.is_file():
        for line in qlog.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            raw_rel = str(rec.get("rel") or "").strip()
            if "/" not in raw_rel:
                continue
            volume, rrel = raw_rel.split("/", 1)
            ingest(
                volume,
                rrel,
                int(rec.get("bytes") or 0),
                "в карантине, вне папки iCloud",
                where=str(rec.get("dst") or ""),
            )

    slog = UPLOAD_SHELF_DIR / "shelf.jsonl"
    if slog.is_file():
        for line in slog.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            raw_rel = str(rec.get("rel") or "").strip()
            if "/" not in raw_rel:
                continue
            volume, rrel = raw_rel.split("/", 1)
            ingest(
                volume,
                rrel,
                int(rec.get("bytes") or 0),
                str(rec.get("reason") or "на полке, заливка не удалась"),
                where=str(rec.get("dst") or ""),
            )

    fail_path = sd / UPLOAD_FAILED_LOG
    if fail_path.is_file():
        for line in fail_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ingest(
                str(rec.get("volume") or ""),
                str(rec.get("rel") or ""),
                int(rec.get("size") or 0),
                str(rec.get("reason") or "ошибка заливки"),
                where=str(rec.get("where") or ""),
                time=str(rec.get("time") or ""),
            )

    manifest = load_manifest(sd / "manifest.jsonl")
    present, partials = index_backup(backup_root)
    items: list[dict[str, Any]] = []
    qroot = QUARANTINE_LOCAL_DIR
    sroot = UPLOAD_SHELF_DIR
    failure_keys = upload_failure_keys(sd)
    for row in by_key.values():
        key = str(row["key"])
        volume = str(row.get("volume") or "")
        rel = str(row.get("rel") or "")
        size = int(row.get("size") or 0)
        if volume and rel and has_yandex_anchor(volume, rel, size):
            continue
        disk_key = disk_rel_key(volume, rel) if volume and rel else key
        path = present.get(disk_key)
        if path is not None:
            exists, dataless, _ = dest_observation(path)
            code = classify_stage(
                manifest.get(key),
                exists=exists,
                dataless=dataless,
                partial=disk_key in partials,
            )
            if code == "g":
                continue
            row = dict(row)
            row["status"] = "local_backup"
            row["path"] = str(path)
        else:
            spath = sroot / f"{row['volume']}/{row['rel']}"
            qpath = qroot / f"{row['volume']}/{row['rel']}"
            if spath.exists():
                row = dict(row)
                row["status"] = "shelf"
                row["path"] = str(spath)
            elif qpath.exists():
                row = dict(row)
                row["status"] = "quarantine"
                row["path"] = str(qpath)
            else:
                row = dict(row)
                row["status"] = "missing"
                row["path"] = ""
        items.append(row)

    items.sort(key=lambda r: (-int(r.get("size") or 0), str(r.get("key"))))
    total_bytes = sum(int(i.get("size") or 0) for i in items)
    return {
        "files": len(items),
        "bytes": total_bytes,
        "items": items,
        "log": str(fail_path),
        "updated_at": utc_now(),
    }


def yandex_route_totals(state_dir: Path) -> dict[str, int]:
    """Anchored + confirmed failures still waiting for mirror (excluded from iCloud plan)."""
    sd = state_dir.resolve()
    anchors = build_yandex_anchors_payload(sd)
    anchored_files = int(anchors.get("files") or 0)
    anchored_bytes = int(anchors.get("bytes") or 0)
    pending_files = 0
    pending_bytes = 0
    fail_path = sd / UPLOAD_FAILED_LOG
    manifest = load_manifest(sd / "manifest.jsonl")
    seen: set[str] = set()
    if fail_path.is_file():
        for line in fail_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            volume = str(rec.get("volume") or "")
            rel = str(rec.get("rel") or "")
            if not volume or not rel:
                continue
            key = f"{volume}:{rel}"
            if key in seen:
                continue
            seen.add(key)
            size = int(rec.get("size") or 0)
            if has_yandex_anchor(volume, rel, size):
                continue
            if (
                classify_stage(
                    manifest.get(key),
                    exists=False,
                    dataless=False,
                    partial=False,
                )
                == "g"
            ):
                continue
            pending_files += 1
            pending_bytes += size
    total_files = anchored_files + pending_files
    total_bytes = anchored_bytes + pending_bytes
    return {
        "anchored_files": anchored_files,
        "anchored_bytes": anchored_bytes,
        "pending_files": pending_files,
        "pending_bytes": pending_bytes,
        "total_files": total_files,
        "total_bytes": total_bytes,
    }


def backup_dest_holds(
    backup_root: Path, volume: str, rel: str, size: int
) -> bool:
    """True when BACKUP still has this inventory file (material or dataless)."""
    for package in (False, True):
        entry = FileEntry(
            volume=volume, rel=rel, src=Path("/dev/null"), size=size, package=package
        )
        dest = dest_for(entry, backup_root)
        if dest_matches_entry(dest, entry):
            return True
    return False


def yandex_only_anchor_totals(
    state_dir: Path,
    backup_root: Path,
    inventory_keys: set[str] | None = None,
    exclude_keys: set[str] | frozenset[str] | None = None,
) -> dict[str, int]:
    """Live Yandex anchors that are no longer in BACKUP — still copied from SSD."""
    files = 0
    bytes_total = 0
    storage = load_storage_locations(state_dir.resolve() / STORAGE_LOCATIONS_LOG)
    seen: set[str] = set()
    root = backup_root.resolve()
    excluded = exclude_keys or ()
    for key, row in storage.items():
        if str(row.get("store")) != "yandex":
            continue
        volume = str(row.get("volume") or "")
        rel = str(row.get("rel") or "")
        if not volume or not rel or key in seen:
            continue
        seen.add(key)
        if key in excluded:
            continue
        if inventory_keys is not None and key not in inventory_keys:
            continue
        size = int(row.get("size") or 0)
        if backup_dest_holds(root, volume, rel, size):
            continue
        files += 1
        bytes_total += size
    return {"files": files, "bytes": bytes_total}


def apply_yandex_ssd_credit(
    progress: dict[str, Any],
    *,
    state_dir: Path,
    backup_root: Path,
    inventory_keys: set[str] | None = None,
    exclude_keys: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Count Yandex-only anchors as SSD copy done (capped at the scan plan)."""
    out = dict(progress)
    files_total = int(out.get("files_total") or 0)
    bytes_total = int(out.get("bytes_total") or 0)
    if files_total <= 0 and bytes_total <= 0:
        return out
    credit = yandex_only_anchor_totals(
        state_dir,
        backup_root,
        inventory_keys=inventory_keys,
        exclude_keys=exclude_keys,
    )
    files_done = int(out.get("files_done") or 0) + int(credit["files"])
    bytes_done = int(out.get("bytes_done") or 0) + int(credit["bytes"])
    if files_total > 0:
        files_done = min(files_done, files_total)
    if bytes_total > 0:
        bytes_done = min(bytes_done, bytes_total)
    out["files_done"] = files_done
    out["bytes_done"] = bytes_done
    return out


_manifest_copy_credit_cache: tuple[str, dict[str, int], frozenset[str]] | None = None


def manifest_copy_credit_totals(
    state_dir: Path,
    *,
    inventory_keys: set[str] | None = None,
) -> tuple[dict[str, int], frozenset[str]]:
    """Inventory keys already a cloud anchor (guaranteed journal or Yandex dest)."""
    global _manifest_copy_credit_cache
    path = (state_dir / "manifest.jsonl").resolve()
    try:
        st = path.stat()
        sig = f"{path}:{st.st_mtime_ns}:{st.st_size}:{0 if inventory_keys is None else len(inventory_keys)}"
    except OSError:
        sig = f"{path}:missing"
    if (
        _manifest_copy_credit_cache is not None
        and _manifest_copy_credit_cache[0] == sig
    ):
        return dict(_manifest_copy_credit_cache[1]), _manifest_copy_credit_cache[2]
    man = load_manifest(path)
    keys: Iterable[str] = inventory_keys if inventory_keys is not None else man.keys()
    files = 0
    bytes_total = 0
    counted: set[str] = set()
    for key in keys:
        row = man.get(key)
        if not row:
            continue
        size = int(row.get("size") or 0)
        if str(row.get("stage") or "") == "guaranteed":
            files += 1
            bytes_total += size
            counted.add(key)
            continue
        if ":" not in key:
            continue
        volume, rel = key.split(":", 1)
        if has_yandex_anchor(volume, rel, size):
            files += 1
            bytes_total += size
            counted.add(key)
    out = {"files": files, "bytes": bytes_total}
    counted_f = frozenset(counted)
    _manifest_copy_credit_cache = (sig, out, counted_f)
    return dict(out), counted_f


def apply_manifest_copy_credit(
    progress: dict[str, Any],
    *,
    state_dir: Path,
    inventory_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Journal cloud anchors survive copy restart; never drop a higher live count."""
    out = dict(progress)
    files_total = int(out.get("files_total") or 0)
    bytes_total = int(out.get("bytes_total") or 0)
    if files_total <= 0 and bytes_total <= 0:
        return out
    credit, _counted = manifest_copy_credit_totals(
        state_dir, inventory_keys=inventory_keys
    )
    files_done = max(int(out.get("files_done") or 0), int(credit["files"]))
    bytes_done = max(int(out.get("bytes_done") or 0), int(credit["bytes"]))
    if files_total > 0:
        files_done = min(files_done, files_total)
    if bytes_total > 0:
        bytes_done = min(bytes_done, bytes_total)
    out["files_done"] = files_done
    out["bytes_done"] = bytes_done
    return out


def apply_plan_copy_credit(
    progress: dict[str, Any],
    *,
    state_dir: Path,
    backup_root: Path,
    inventory_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Journal anchors plus Yandex-only dests, without double-counting the same key."""
    out = apply_manifest_copy_credit(
        progress, state_dir=state_dir, inventory_keys=inventory_keys
    )
    _credit, counted = manifest_copy_credit_totals(
        state_dir, inventory_keys=inventory_keys
    )
    return apply_yandex_ssd_credit(
        out,
        state_dir=state_dir,
        backup_root=backup_root,
        inventory_keys=inventory_keys,
        exclude_keys=counted,
    )


def build_destination_summary(
    *,
    state_dir: Path,
    bytes_total: int,
    dataless_bytes: int,
) -> dict[str, Any]:
    """Split plan volume: iCloud target vs Yandex failure route (anchored + pending)."""
    y = yandex_route_totals(state_dir)
    y_bytes = int(y["total_bytes"])
    plan = max(0, int(bytes_total))
    icloud_target = max(0, plan - y_bytes)
    done = min(max(0, int(dataless_bytes)), icloud_target)
    return {
        "plan_bytes": plan,
        "icloud": {
            "target_bytes": icloud_target,
            "done_bytes": done,
            "remain_bytes": max(0, icloud_target - done),
        },
        "yandex": dict(y),
    }


def build_yandex_anchors_payload(state_dir: Path | None = None) -> dict[str, Any]:
    """Anchors in local Yandex folder (storage_locations + on-disk size check)."""
    sd = (state_dir or DEFAULT_STATE_DIR).resolve()
    storage = load_storage_locations(sd / STORAGE_LOCATIONS_LOG)
    items: list[dict[str, Any]] = []
    files = 0
    bytes_total = 0
    missing = 0
    size_mismatch = 0
    for key, row in storage.items():
        if str(row.get("store")) != "yandex":
            continue
        volume = str(row.get("volume") or "")
        rel = str(row.get("rel") or "")
        if not volume or not rel:
            continue
        size = int(row.get("size") or 0)
        path_s = str(row.get("path") or "") or str(yandex_dest_path(volume, rel))
        p = Path(path_s)
        if not p.is_file():
            missing += 1
            continue
        try:
            actual = p.stat().st_size
        except OSError:
            missing += 1
            continue
        if size > 0 and actual != size:
            size_mismatch += 1
            continue
        use_size = size if size > 0 else actual
        files += 1
        bytes_total += use_size
        items.append(
            {
                "key": key,
                "volume": volume,
                "rel": rel,
                "size": use_size,
                "path": str(p),
                "restore_to_ssd": str(row.get("restore_to_ssd") or f"/Volumes/{volume}/{rel}"),
                "note": str(row.get("note") or ""),
                "time": str(row.get("time") or ""),
            }
        )
    items.sort(key=lambda r: (-int(r.get("size") or 0), str(r.get("key"))))
    root = YANDEX_KDATA_ROOT.resolve()
    root_exists = root.is_dir()
    return {
        "root": str(root),
        "root_exists": root_exists,
        "mirror_enabled": yandex_mirror_enabled(),
        "files": files,
        "bytes": bytes_total,
        "missing_on_disk": missing,
        "size_mismatch": size_mismatch,
        "journal_entries": sum(
            1 for r in storage.values() if str(r.get("store")) == "yandex"
        ),
        "items": items,
        "updated_at": utc_now(),
    }


def classify_stage(
    row: dict[str, Any] | None,
    *,
    exists: bool,
    dataless: bool,
    partial: bool,
) -> str:
    """d disk, p copying, c copied, u on iCloud, g guaranteed, y alt cloud, x dest without hash."""
    stage = str((row or {}).get("stage") or "")
    hashed = bool(row and row.get("sha256"))
    if stage == "guaranteed" or (hashed and dataless):
        return "g"
    if stage == "uploaded":
        return "u"
    if hashed and exists:
        return "c"
    if partial:
        return "p"
    if exists:
        return "x"
    return "d"


def dest_observation(dest: Path) -> tuple[bool, bool, bool]:
    partial = partial_for(dest)
    try:
        st = os.stat(dest)
    except OSError as exc:
        if getattr(exc, "errno", None) == 11:
            try:
                if dest.exists():
                    return True, is_dataless(dest), partial.is_file()
            except OSError:
                pass
        try:
            return False, False, partial.is_file()
        except OSError:
            return False, False, False
    return True, bool(getattr(st, "st_flags", 0) & SF_DATALESS), False


def map_file_observation(
    row: dict[str, Any] | None,
    disk_key: str,
    present: dict[str, Path],
    partials: set[str],
) -> tuple[bool, bool, bool]:
    """Manifest stage + backup index; stat dest when stage is not yet guaranteed."""
    if disk_key in partials:
        return False, False, True
    path = present.get(disk_key)
    if path is None:
        return False, False, False
    stage = str((row or {}).get("stage") or "")
    if stage == "guaranteed":
        return True, True, False
    exists, dataless, partial = dest_observation(path)
    if partial:
        return False, False, True
    return exists, dataless, False


def index_backup(root: Path) -> tuple[dict[str, Path], set[str]]:
    present: dict[str, Path] = {}
    partials: set[str] = set()
    if not root.is_dir():
        return present, partials
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False):
                continue
            is_partial = name.endswith(PARTIAL_TAG)
            bare = name[: -len(PARTIAL_TAG)] if is_partial else name
            if not bare:
                continue
            path = Path(dirpath) / (bare if is_partial else name)
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if len(rel.parts) < 2:
                continue
            key = f"{rel.parts[0]}:{Path(*rel.parts[1:]).as_posix()}"
            if is_partial:
                partials.add(key)
            else:
                present[key] = Path(dirpath) / name
    return present, partials


def write_inventory(path: Path, files: list[FileEntry]) -> None:
    """inventory.jsonl — paths may contain UTF-16 surrogates from APFS names."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", errors="surrogatepass") as f:
        for entry in files:
            row: dict[str, Any] = {
                "volume": entry.volume,
                "rel": entry.rel,
                "size": entry.size,
            }
            if entry.package:
                row["package"] = True
            f.write(json_dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(path)


def read_inventory(path: Path) -> list[tuple[str, str, int, bool]]:
    rows: list[tuple[str, str, int, bool]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8", errors="surrogatepass").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        vol = row.get("volume")
        rel = row.get("rel")
        if not vol or not rel:
            continue
        try:
            size = int(row.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        rows.append((str(vol), str(rel), size, bool(row.get("package"))))
    return rows


def _sync_out_file(out_f) -> None:
    out_f.flush()
    os.fsync(out_f.fileno())


def icloud_item_state(path: Path) -> tuple[bool, bool] | None:
    """(uploaded, uploading) from File Provider. None if the query failed."""
    info = icloud_item_upload_info(path)
    if info is None:
        return None
    return info[0], info[1]


def icloud_item_upload_info(path: Path) -> tuple[bool, bool, int] | None:
    """(uploaded, uploading, transferred_bytes). None if the query failed."""
    try:
        r = subprocess.run(
            ["fileproviderctl", "evaluate", str(path)],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = r.stdout or ""
    if "isUploaded" not in text:
        return None
    uploaded = "isUploaded = 1" in text
    uploading = "isUploading = 1" in text
    transferred = 0
    match = re.search(r"\bisz\s*=\s*(\d+)", text)
    if match:
        transferred = int(match.group(1))
    return uploaded, uploading, transferred


def _try_brctl_evict(path: Path) -> tuple[bool, str]:
    """Evict only after iCloud has the bytes. Evict before that stalls the upload."""
    pkg = enclosing_package(path)
    target = pkg if pkg is not None else path
    if is_dataless(path) and (pkg is None or not has_local_bytes(target)):
        return True, "guaranteed"
    state = icloud_item_state(target)
    if state is None or not state[0] or state[1]:
        return False, ""
    path = target
    try:
        r = subprocess.run(
            ["brctl", "evict", str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    err = f"{r.stderr or ''}{r.stdout or ''}"
    if "-2008" in err or "невозможно исключить" in err.lower():
        return False, ""
    if is_dataless(path):
        return True, "guaranteed"
    return False, ""


def partial_for(dest: Path) -> Path:
    """Incomplete copies stay outside iCloud Drive so bird does not upload them."""
    folder = DEFAULT_ICLOUD_CACHE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(utf8_bytes(os.path.abspath(dest))).hexdigest()[:20]
    return folder / f"{key}{PARTIAL_TAG}"


def _commit_file_into_backup(src: Path, dest: Path) -> None:
    """Place file bytes into CloudDocs the same way SSD copy does (via cache partial)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = partial_for(dest)
    partial.parent.mkdir(parents=True, exist_ok=True)
    if partial.exists():
        partial.unlink()
    shutil.copy2(src, partial)
    partial.replace(dest)


def reingest_stuck_local_file(
    path: Path,
    backup_root: Path,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Re-commit a stuck local file through partial_for so File Provider registers upload."""
    log_fn = log or _bird_stall_log
    if not path.is_file():
        return False
    try:
        rel = path.relative_to(backup_root)
    except ValueError:
        return False
    qpath = QUARANTINE_LOCAL_DIR / rel
    qpath.parent.mkdir(parents=True, exist_ok=True)
    try:
        if qpath.exists():
            qpath.unlink()
        shutil.copy2(path, qpath)
        path.unlink()
        _commit_file_into_backup(qpath, path)
        if qpath.is_file():
            qpath.unlink(missing_ok=True)
    except OSError as exc:
        log_fn(f"reingest: {rel}: {exc}")
        return False
    log_fn(f"reingest: {rel} — снова в очереди заливки")
    return True


def migrate_quarantine_to_cache() -> int:
    """Move legacy quarantine_local from Output/iCloudOffload into the app cache."""
    legacy = LEGACY_QUARANTINE_LOCAL_DIR
    if not legacy.is_dir():
        return 0
    QUARANTINE_LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    moved = 0
    for item in list(legacy.iterdir()):
        target = QUARANTINE_LOCAL_DIR / item.name
        try:
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            shutil.move(str(item), str(target))
            moved += 1
        except OSError:
            continue
    try:
        legacy.rmdir()
    except OSError:
        pass
    return moved


def migrate_upload_shelf_to_cache() -> int:
    """Move legacy upload_shelf from Output/iCloudOffload into the app cache."""
    legacy = LEGACY_UPLOAD_SHELF_DIR
    if not legacy.is_dir():
        return 0
    UPLOAD_SHELF_DIR.mkdir(parents=True, exist_ok=True)
    moved = 0
    for item in list(legacy.iterdir()):
        target = UPLOAD_SHELF_DIR / item.name
        try:
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            shutil.move(str(item), str(target))
            moved += 1
        except OSError:
            continue
    try:
        legacy.rmdir()
    except OSError:
        pass
    return moved


def migrate_partial_cache() -> int:
    """Move legacy partials from Output/iCloudOffload/partials into the app cache."""
    old = LEGACY_PARTIALS_DIR
    if not old.is_dir():
        return 0
    new = DEFAULT_ICLOUD_CACHE_DIR
    new.mkdir(parents=True, exist_ok=True)
    moved = 0
    for path in old.iterdir():
        if not path.is_file() or not path.name.endswith(PARTIAL_TAG):
            continue
        target = new / path.name
        try:
            if target.is_file() and target.stat().st_size >= path.stat().st_size:
                path.unlink()
            else:
                os.replace(path, target)
            moved += 1
        except OSError:
            continue
    return moved


def _tcp_upload_busy() -> bool | None:
    """True/False from bird/cloudd sockets; None if processes missing."""
    saw_proc = False
    for name in ("bird", "cloudd"):
        try:
            found = subprocess.run(
                ["pgrep", "-x", name],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        pids = [pid for pid in (found.stdout or "").split() if pid]
        if not pids:
            continue
        saw_proc = True
        for pid in pids:
            try:
                socks = subprocess.run(
                    ["lsof", "-nP", "-a", "-p", pid, "-iTCP"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            for line in (socks.stdout or "").splitlines():
                if "->" not in line:
                    continue
                if "127.0.0.1" in line or "[::1]" in line:
                    continue
                if "ESTABLISHED" in line or "SYN_SENT" in line:
                    return True
    if not saw_proc:
        return None
    return False


def cloud_upload_busy() -> bool:
    """True when bird/cloudd have a non-local upload socket.

    Do not trust File Provider isUploading alone (often stuck with isz=0).
    Stall progress is queue bytes shrinking; sockets count as live upload.
    """
    tcp = _tcp_upload_busy()
    if tcp is True:
        return True
    # Missing daemons: treat as busy so we do not thrash restart loops.
    return tcp is None


def _restart_bird_body(*, hard: bool) -> None:
    names = ("bird", "cloudd")
    sig = ["-9"] if hard else []
    for name in names:
        try:
            subprocess.run(
                ["killall", *sig, name], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    uid = os.getuid()
    for label in ("com.apple.bird", "com.apple.cloudd"):
        try:
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    for _ in range(50):
        try:
            found = subprocess.run(
                ["pgrep", "-x", "bird"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if (found.stdout or "").strip():
            time.sleep(2.0)
            return
        time.sleep(0.5)


def restart_bird(*, hard: bool = False) -> None:
    """Bounce upload daemons. Never kill fileproviderd — that drops item IDs."""
    _restart_bird_body(hard=hard)


def nudge_stuck_local_uploads(
    *, root: Path | None = None, limit: int = BIRD_NUDGE_AFTER_RESTART
) -> int:
    """Touch largest still-local BACKUP files so bird requeues after a bounce."""
    base = root or DEFAULT_BACKUP_ROOT
    if not base.is_dir() or limit <= 0:
        return 0
    sized: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIR_NAMES
        ]
        for name in filenames:
            if name.startswith(".") or name.endswith(PARTIAL_TAG):
                continue
            if is_sync_junk(name):
                continue
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if getattr(st, "st_blocks", 1) == 0:
                continue
            target = enclosing_package(path) or path
            sized.append((int(st.st_size), target))
    sized.sort(key=lambda item: item[0], reverse=True)
    nudged = 0
    seen: set[Path] = set()
    for _, path in sized:
        if path in seen:
            continue
        seen.add(path)
        try:
            os.utime(path, None)
            nudged += 1
        except OSError:
            continue
        if nudged >= limit:
            break
    return nudged


_bird_stall_guard = threading.Lock()
_bird_idle_since: float | None = None
_bird_last_restart_at = 0.0
_bird_last_queue_bytes: int | None = None
_bird_last_drive_local_bytes: int | None = None
_bird_soft_restarts = 0
_bird_stall_loop_started = False
_queue_rate_guard = threading.Lock()
_queue_rate_samples: list[tuple[float, int]] = []
QUEUE_RATE_WINDOW_SEC = 600.0
UPLOAD_STALL_UI_SEC = 60.0


def _bird_stall_log(msg: str) -> None:
    """stderr only — the server redirects it into icloud_offload.log."""
    print(f"{datetime.now().strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def note_queue_bytes(queue_bytes: int) -> None:
    """Record queue size samples for upload speed / stall in the UI."""
    now = time.monotonic()
    qb = max(0, int(queue_bytes))
    with _queue_rate_guard:
        samples = _queue_rate_samples
        if samples and abs(samples[-1][1] - qb) < 1 and now - samples[-1][0] < 2.0:
            samples[-1] = (now, qb)
        else:
            samples.append((now, qb))
        cutoff = now - QUEUE_RATE_WINDOW_SEC
        _queue_rate_samples[:] = [s for s in samples if s[0] >= cutoff]


def queue_upload_rate(remain_bytes: int) -> dict[str, Any]:
    """Average upload speed from shrinking local queue bytes."""
    now = time.monotonic()
    with _queue_rate_guard:
        samples = list(_queue_rate_samples)
    if len(samples) < 2:
        return {"bps": None, "eta_s": None, "elapsed_s": 0.0, "idle_s": None}
    t0, b0 = samples[0]
    t1, b1 = samples[-1]
    elapsed = max(0.0, t1 - t0)
    dropped = max(0, b0 - b1)
    idle_s = elapsed
    for i in range(len(samples) - 1, 0, -1):
        if samples[i][1] < samples[i - 1][1]:
            idle_s = max(0.0, now - samples[i][0])
            break
    if elapsed < 5.0 or dropped <= 0:
        return {
            "bps": None,
            "eta_s": None,
            "elapsed_s": round(elapsed, 1),
            "idle_s": round(idle_s, 1),
        }
    bps = dropped / elapsed
    remain = max(0, int(remain_bytes))
    return {
        "bps": round(bps, 1),
        "eta_s": round(remain / bps, 1) if bps > 0 and remain > 0 else None,
        "elapsed_s": round(elapsed, 1),
        "idle_s": round(idle_s, 1),
    }


def bird_upload_view(*, probe_busy: bool = True) -> dict[str, Any]:
    """Live upload activity for the dashboard (busy / stalled / rate)."""
    snap = icloud_link_snapshot()
    walked = backup_local_queue_snapshot()
    qf = walked.get("files")
    qb = walked.get("bytes")
    qb_i = int(qb) if isinstance(qb, int) else 0
    note_queue_bytes(qb_i)
    rate = queue_upload_rate(qb_i)
    with _bird_stall_guard:
        idle_since = _bird_idle_since
    idle_s = (
        max(0.0, time.monotonic() - idle_since) if idle_since is not None else 0.0
    )
    if rate.get("idle_s") is not None and (
        idle_since is None or float(rate["idle_s"]) > idle_s
    ):
        idle_s = float(rate["idle_s"])
    # probe_busy=False under status lock: skip lsof.
    busy = cloud_upload_busy() if probe_busy else None
    # No TCP (VPN) ≠ idle; UI stalled only when socket probe says not busy.
    stalled = qb_i > 0 and idle_s >= UPLOAD_STALL_UI_SEC and busy is False
    return {
        "busy": busy is True,
        "stalled": stalled,
        "idle_s": round(idle_s, 1),
        "queue_files": qf,
        "queue_bytes": qb,
        "bps": rate.get("bps"),
        "eta_s": rate.get("eta_s"),
        "checked_at": snap.get("checked_at"),
    }


def tick_bird_stall(
    *,
    queue_files: int | None = None,
    queue_bytes: int | None = None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Restart bird after idle with no sockets and no shrinking queue."""
    global _bird_idle_since, _bird_last_restart_at, _bird_last_queue_bytes
    global _bird_soft_restarts, _bird_last_drive_local_bytes
    log_fn = log or _bird_stall_log
    walked = backup_local_queue_snapshot(force=True)
    queue_files = int(walked.get("files") or 0)
    queue_bytes = int(walked.get("bytes") or 0)
    note_queue_bytes(queue_bytes)
    drive_local = icloud_link_snapshot().get("local_bytes")
    drive_local_i = int(drive_local) if isinstance(drive_local, int) else None

    now = time.monotonic()
    do_restart = False
    hard = False
    with _bird_stall_guard:
        if queue_files <= 0 or queue_bytes <= 0:
            _bird_idle_since = None
            _bird_last_queue_bytes = 0
            _bird_last_drive_local_bytes = None
            _bird_soft_restarts = 0
            return False

        busy = cloud_upload_busy()
        progressed = (
            _bird_last_queue_bytes is not None
            and queue_bytes < _bird_last_queue_bytes
        )
        if (
            not progressed
            and drive_local_i is not None
            and _bird_last_drive_local_bytes is not None
            and drive_local_i < _bird_last_drive_local_bytes
        ):
            progressed = True
        _bird_last_queue_bytes = queue_bytes
        if drive_local_i is not None:
            _bird_last_drive_local_bytes = drive_local_i

        if busy or progressed:
            _bird_idle_since = None
            if progressed:
                _bird_soft_restarts = 0
            return False

        if _bird_idle_since is None:
            _bird_idle_since = now
            return False

        stall_sec = BIRD_STALL_SEC
        if queue_files == 1 and queue_bytes >= QUARANTINE_LOCAL_MIN_BYTES:
            stall_sec = BIRD_STALL_SEC * 4
        if now - _bird_idle_since < stall_sec:
            return False
        if now - _bird_last_restart_at < BIRD_RESTART_COOLDOWN_SEC:
            return False

        _bird_last_restart_at = now
        _bird_idle_since = None
        _bird_soft_restarts += 1
        hard = _bird_soft_restarts >= 3
        if hard:
            _bird_soft_restarts = 0
        do_restart = True

    if not do_restart:
        return False

    kind = "жёстко" if hard else "мягко"
    log_fn(
        "bird завис "
        f"({queue_files} файлов / {_fmt_bytes(queue_bytes)} в очереди без прогресса), "
        f"перезапускаю {kind}"
    )
    restart_bird(hard=hard)
    nudged = nudge_stuck_local_uploads()
    if nudged:
        log_fn(f"подтолкнул очередь iCloud: {nudged} крупных файлов")
    return True


def backup_has_local(root: Path) -> bool:
    if not root.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith(".") or name.endswith(PARTIAL_TAG):
                continue
            path = Path(dirpath) / name
            if not is_dataless(path):
                return True
    return False


def drop_sync_junk(root: Path) -> int:
    """Remove local lock/temp copies. Originals on the SSD stay."""
    if not root.is_dir():
        return 0
    removed = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if is_dataless(path) or not is_sync_junk(name, size):
                continue
            try:
                path.unlink()
            except OSError:
                continue
            removed += 1
    return removed


def quarantine_icloud_partials(root: Path) -> int:
    if not root.is_dir():
        return 0
    moved = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if not name.endswith(PARTIAL_TAG):
                continue
            src = Path(dirpath) / name
            dest = Path(dirpath) / name[: -len(PARTIAL_TAG)]
            target = partial_for(dest)
            try:
                src_size = src.stat().st_size
                if target.is_file() and target.stat().st_size >= src_size:
                    src.unlink()
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, target)
            except OSError:
                continue
            moved += 1
    return moved


def release_stuck_junk(pending: set[Path]) -> int:
    dropped = 0
    for path in list(pending):
        try:
            size = path.stat().st_size
        except OSError:
            pending.discard(path)
            dropped += 1
            continue
        if is_dataless(path) or not is_sync_junk(path.name, size):
            continue
        pending.discard(path)
        try:
            path.unlink()
        except OSError:
            pass
        dropped += 1
    return dropped


def _material_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def maybe_heal_zero_isz_upload(
    paths: Iterable[Path],
    *,
    backup_root: Path,
    state_dir: Path,
    zero_isz_since: dict[Path, float],
    zero_isz_attempts: dict[Path, int],
    last_heal_at: float,
    now_mono: float,
    log: Callable[[str], None] | None = None,
) -> float:
    """Restart bird when File Provider claims upload but transferred bytes stay at 0."""
    log_fn = log or _bird_stall_log
    if now_mono - last_heal_at < _ZERO_ISZ_HEAL_COOLDOWN:
        return last_heal_at
    worst: Path | None = None
    worst_size = 0
    for path in paths:
        info = icloud_item_upload_info(path)
        if info is None:
            zero_isz_since.pop(path, None)
            continue
        uploaded, uploading, transferred = info
        if uploaded or not uploading:
            zero_isz_since.pop(path, None)
            continue
        if transferred > 0:
            zero_isz_since.pop(path, None)
            continue
        zero_isz_since.setdefault(path, now_mono)
        if now_mono - zero_isz_since[path] < ZERO_ISZ_STUCK_SEC:
            continue
        try:
            sz = int(path.stat().st_size)
        except OSError:
            sz = 0
        if sz >= worst_size:
            worst_size = sz
            worst = path
    if worst is None:
        return last_heal_at
    tries = int(zero_isz_attempts.get(worst) or 0)
    zero_isz_attempts[worst] = tries + 1
    if tries >= 4:
        manifest = load_manifest(state_dir / "manifest.jsonl")
        ent = entry_for_backup_path(backup_root, worst, manifest)
        if ent and move_failed_upload_to_shelf(
            worst,
            backup_root=backup_root,
            state_dir=state_dir,
            entry=ent,
            reason="isz=0 без прогресса — на полку, заливка следующего",
            log=log_fn,
        ):
            zero_isz_since.pop(worst, None)
            zero_isz_attempts.pop(worst, None)
            return now_mono
    if tries >= 3:
        log_fn(f"isz=0 при isUploading: {worst.name} — reingest через partial")
        reingest_stuck_local_file(worst, backup_root, log=log_fn)
    elif tries >= 2:
        log_fn(
            f"isz=0 при isUploading: {worst.name} — мягкий перезапуск bird (VPN не трогаем)"
        )
        restart_bird(hard=False)
        nudged = nudge_stuck_local_uploads(limit=BIRD_NUDGE_AFTER_RESTART)
        if nudged:
            log_fn(f"подтолкнул очередь iCloud: {nudged} крупных файлов")
    else:
        log_fn(f"isz=0 при isUploading: {worst.name} — подталкиваю без перезапуска bird")
        nudged = nudge_stuck_local_uploads(limit=BIRD_NUDGE_AFTER_RESTART)
        if nudged:
            log_fn(f"подтолкнул очередь iCloud: {nudged} крупных файлов")
        try:
            os.utime(worst, None)
        except OSError:
            pass
    zero_isz_since.pop(worst, None)
    return now_mono


def wait_upload(
    paths: list[Path],
    *,
    pause_check: Callable[[], bool],
    replan_check: Callable[[], bool] | None = None,
    on_settled: Callable[[Path, str], None] | None = None,
    on_link: Callable[[bool, str], None] | None = None,
    on_tick: Callable[[int], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    backup_root: Path | None = None,
    state_dir: Path | None = None,
) -> None:
    """Stat away dataless files. Evict the largest already-uploaded copies first."""
    root = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
    sd = (state_dir or DEFAULT_STATE_DIR).resolve()
    deadline = time.time() + UPLOAD_TIMEOUT_SEC
    pending = set(paths)
    total = len(paths)
    settled = 0
    last_try: dict[Path, float] = {}
    last_dirty = 0.0
    last_stall_tick = 0.0
    last_zero_isz_heal = 0.0
    zero_isz_since: dict[Path, float] = {}
    zero_isz_attempts: dict[Path, int] = {}
    link_up = True

    def progress(op: str, path: Path | None, index: int, round_n: int) -> None:
        if on_progress:
            on_progress(
                {
                    "op": op,
                    "file": str(path) if path else "",
                    "index": index,
                    "round": round_n,
                    "pending": len(pending),
                    "total": total,
                    "settled": settled,
                }
            )
        if on_tick:
            on_tick(len(pending))

    while pending:
        if replan_check and replan_check():
            return
        if pause_check():
            progress("пауза", None, 0, len(pending))
            time.sleep(UPLOAD_POLL_SEC)
            continue
        round_n = len(pending)
        progress("смотрю, что уже в iCloud", None, 0, round_n)
        for path in list(pending):
            if not path.exists():
                pending.discard(path)
                continue
            if upload_settled(path):
                pending.discard(path)
                settled += 1
                if on_settled:
                    on_settled(path, "guaranteed")
        if not pending:
            break
        now_mono = time.monotonic()
        if now_mono - last_dirty >= 120.0:
            pkgs = {
                enclosing_package(p) or p
                for p in pending
                if enclosing_package(p) is not None
            }
            for pkg in pkgs:
                try:
                    os.utime(pkg, None)
                except OSError:
                    pass
            last_dirty = now_mono
        snap = icloud_link_snapshot()
        if snap.get("ok") is False:
            detail = str(snap.get("detail") or "iCloud недоступен")
            if link_up and on_link:
                on_link(False, detail)
            link_up = False
            progress("нет связи с iCloud", None, 0, len(pending))
            time.sleep(CLOUD_RETRY_SEC)
            continue
        if not link_up and snap.get("ok") is True:
            link_up = True
            if on_link:
                on_link(True, str(snap.get("detail") or ""))
            deadline = time.time() + UPLOAD_TIMEOUT_SEC
        if time.time() > deadline:
            raise TimeoutError("iCloud upload wait timed out")
        now_mono = time.monotonic()
        last_zero_isz_heal = maybe_heal_zero_isz_upload(
            pending,
            backup_root=root,
            state_dir=sd,
            zero_isz_since=zero_isz_since,
            zero_isz_attempts=zero_isz_attempts,
            last_heal_at=last_zero_isz_heal,
            now_mono=now_mono,
        )
        now = time.time()
        due = [
            path
            for path in pending
            if now - last_try.get(path, 0.0) >= EVICT_MIN_INTERVAL
        ]
        due.sort(key=_material_size, reverse=True)
        due = due[:EVICT_PARALLEL]
        before = settled
        for offset in range(0, len(due), EVICT_PARALLEL):
            chunk = due[offset : offset + EVICT_PARALLEL]
            progress("проверяю заливку", chunk[0], offset + 1, len(due))
            with ThreadPoolExecutor(max_workers=len(chunk)) as pool:
                futures = {
                    pool.submit(_try_brctl_evict, path): path for path in chunk
                }
                for fut in as_completed(futures):
                    path = futures[fut]
                    last_try[path] = now
                    try:
                        ok, _stage = fut.result()
                    except Exception:
                        ok = False
                    if ok and upload_settled(path):
                        pending.discard(path)
                        settled += 1
                        if on_settled:
                            on_settled(path, "guaranteed")
                    progress("проверяю заливку", path, offset + 1, len(due))
        if pending:
            if now_mono - last_stall_tick >= 60.0:
                tick_bird_stall()
                last_stall_tick = now_mono
            progress("жду следующую проверку", None, 0, len(pending))
            time.sleep(UPLOAD_POLL_SEC)


def evict_paths(
    paths: list[Path],
    on_settled: Callable[[Path, str], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> list[str]:
    errors: list[str] = []
    total = len(paths)
    settled = 0
    for index, path in enumerate(paths, start=1):
        if on_progress:
            on_progress(
                {
                    "op": "освобождаю диск",
                    "file": str(path),
                    "index": index,
                    "round": total,
                    "pending": total - settled,
                    "total": total,
                    "settled": settled,
                }
            )
        ok, _stage = _try_brctl_evict(path)
        if ok and is_dataless(path):
            settled += 1
            if on_settled:
                on_settled(path, "guaranteed")
            if on_progress:
                on_progress(
                    {
                        "op": "байты с диска ушли",
                        "file": str(path),
                        "index": index,
                        "round": total,
                        "pending": total - settled,
                        "total": total,
                        "settled": settled,
                    }
                )
            continue
        errors.append(f"{path}: ещё не в iCloud")
    return errors


def reclaim_uploaded_locals(
    root: Path,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Drop local bytes of files already stored in iCloud. Leaves in-flight uploads."""
    if not root.is_dir():
        return 0
    paths: list[Path] = []
    seen = 0
    last_report = 0.0

    def report(
        op: str,
        path: Path | None,
        counter: str,
        *,
        force: bool = False,
        index: int = 0,
        total: int = 0,
        pending: int = 0,
        settled: int = 0,
    ) -> None:
        nonlocal last_report
        now = time.time()
        if not force and now - last_report < 0.75:
            return
        last_report = now
        if not on_progress:
            return
        on_progress(
            {
                "op": op,
                "file": str(path) if path else "",
                "counter": counter,
                "index": index,
                "round": total,
                "pending": pending,
                "total": total,
                "settled": settled,
            }
        )

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            if is_sync_junk(name):
                continue
            path = Path(dirpath) / name
            seen += 1
            local = has_local_bytes(path)
            pkg = enclosing_package(path)
            if local and pkg is not None and pkg != path:
                path = pkg
            if local and path not in paths:
                paths.append(path)
            if local or seen % 400 == 0:
                report(
                    "ищу файлы, которые ещё занимают диск",
                    path,
                    f"просмотрено {seen}, на диске ещё {len(paths)}. "
                    "Копирование с SSD ещё не началось",
                    index=seen,
                    pending=len(paths),
                )
    total = len(paths)
    removed = 0
    report(
        "освобождаю диск",
        paths[0] if paths else None,
        f"0 из {total}. Копирование с SSD начнётся после этого прохода",
        force=True,
        total=total,
        pending=total,
    )
    for offset in range(0, total, EVICT_PARALLEL):
        chunk = paths[offset : offset + EVICT_PARALLEL]
        report(
            "освобождаю диск",
            chunk[0],
            f"{removed} из {total}. "
            "Копирование с SSD начнётся после этого прохода",
            force=True,
            index=offset + 1,
            total=total,
            pending=total - removed,
            settled=removed,
        )
        with ThreadPoolExecutor(max_workers=len(chunk)) as pool:
            futures = [pool.submit(_try_brctl_evict, path) for path in chunk]
            for fut in as_completed(futures):
                try:
                    ok, _stage = fut.result()
                except Exception:
                    ok = False
                if ok:
                    removed += 1
    return removed


def sha256_file(path: Path, *, chunk: int = CHUNK_SIZE) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def sha256_tree(root: Path) -> str:
    _total, digest = sha256_package(root)
    return digest


def _open_src_readonly(
    entry: FileEntry,
    *,
    volume_free: threading.Event | None,
    offset: int,
) -> int:
    src_fd = os.open(str(entry.src), os.O_RDONLY)
    try:
        fcntl.fcntl(src_fd, F_NOCACHE, 1)
    except OSError:
        pass
    if offset:
        os.lseek(src_fd, offset, os.SEEK_SET)
    if volume_free is not None:
        volume_free.clear()
    return src_fd


def _rmtree_safe(path: Path) -> None:
    if not path.exists():
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def copy_package_and_verify(
    entry: FileEntry,
    dest: Path,
    *,
    pause_check: Callable[[], bool],
    stop_check: Callable[[], bool],
    on_chunk: Callable[[int], None] | None = None,
    replan_check: Callable[[], bool] | None = None,
    volume_free: threading.Event | None = None,
) -> tuple[str, int]:
    """Copy a bundle (.app, …) as one tree; partial path is a sibling staging directory."""
    partial = partial_for(dest)
    _rmtree_safe(partial)
    _rmtree_safe(dest)
    while pause_check() or (replan_check and replan_check()):
        if volume_free is not None:
            volume_free.set()
        if stop_check():
            raise StopIteration("stop")
        if replan_check and replan_check():
            raise ReplanAfterCleanup()
        time.sleep(0.25)
    if volume_free is not None:
        volume_free.clear()
    shutil.copytree(entry.src, partial, symlinks=True)
    if on_chunk:
        on_chunk(entry.size)
    if package_size_bytes(partial) != entry.size:
        _rmtree_safe(partial)
        raise ValueError(f"package size mismatch after copy: {entry.rel}")
    digest = sha256_tree(partial)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(partial, dest)
    if package_size_bytes(dest) != entry.size or sha256_tree(dest) != digest:
        _rmtree_safe(dest)
        raise ValueError(f"package hash verify failed: {entry.rel}")
    if volume_free is not None:
        volume_free.set()
    return digest, entry.size


def copy_and_verify(
    entry: FileEntry,
    dest: Path,
    *,
    pause_check: Callable[[], bool],
    stop_check: Callable[[], bool],
    on_chunk: Callable[[int], None] | None = None,
    replan_check: Callable[[], bool] | None = None,
    volume_free: threading.Event | None = None,
) -> tuple[str, int]:
    """Copy src→dest with resume on partial. on_chunk receives bytes written so far."""
    if entry.package:
        return copy_package_and_verify(
            entry,
            dest,
            pause_check=pause_check,
            stop_check=stop_check,
            on_chunk=on_chunk,
            replan_check=replan_check,
            volume_free=volume_free,
        )
    for _ in range(8):
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            break
        except OSError as exc:
            if getattr(exc, "errno", None) != 11:
                raise
            time.sleep(0.4)
    partial = partial_for(dest)
    h = hashlib.sha256()
    written = 0
    if partial.is_file():
        written = partial.stat().st_size
        with partial.open("rb") as rf:
            while True:
                block = rf.read(CHUNK_SIZE)
                if not block:
                    break
                h.update(block)
    src_fd: int | None = None

    def release_src() -> None:
        nonlocal src_fd
        if src_fd is not None:
            os.close(src_fd)
            src_fd = None
            if volume_free is not None:
                volume_free.set()

    def wait_while_blocked(out_f) -> None:
        nonlocal src_fd
        paused_synced = False
        while pause_check() or (replan_check and replan_check()):
            if not paused_synced:
                _sync_out_file(out_f)
                paused_synced = True
            release_src()
            if stop_check():
                raise StopIteration("stop")
            if replan_check and replan_check():
                raise ReplanAfterCleanup()
            time.sleep(0.25)
        if src_fd is None:
            src_fd = _open_src_readonly(
                entry, volume_free=volume_free, offset=written
            )

    try:
        with partial.open("ab") as out_f:
            src_fd = _open_src_readonly(
                entry, volume_free=volume_free, offset=written
            )
            while True:
                wait_while_blocked(out_f)
                if stop_check():
                    raise StopIteration("stop")
                if replan_check and replan_check():
                    release_src()
                    raise ReplanAfterCleanup()
                block = os.read(src_fd, CHUNK_SIZE)
                if not block:
                    break
                out_f.write(block)
                h.update(block)
                written += len(block)
                if on_chunk:
                    on_chunk(written)
            _sync_out_file(out_f)
    finally:
        release_src()
    digest = h.hexdigest()
    if partial.stat().st_size != entry.size:
        partial.unlink(missing_ok=True)
        raise ValueError(f"size mismatch after copy: {entry.rel}")
    partial.replace(dest)
    verify = sha256_file(dest)
    if verify != digest or dest.stat().st_size != entry.size:
        dest.unlink(missing_ok=True)
        raise ValueError(f"hash verify failed: {entry.rel}")
    return digest, written


def batch_byte_limit() -> int:
    free = disk_free_bytes(Path("/"))
    cap = max(0, free - RESERVE_BYTES)
    return min(MAX_BATCH_BYTES, cap)


def plan_batches(files: list[FileEntry]) -> list[list[FileEntry]]:
    limit = batch_byte_limit()
    if limit <= 0:
        return [files] if files else []
    batches: list[list[FileEntry]] = []
    current: list[FileEntry] = []
    cur_bytes = 0
    for entry in files:
        if entry.size > limit:
            if current:
                batches.append(current)
                current = []
                cur_bytes = 0
            batches.append([entry])
            continue
        if cur_bytes + entry.size > limit and current:
            batches.append(current)
            current = []
            cur_bytes = 0
        current.append(entry)
        cur_bytes += entry.size
    if current:
        batches.append(current)
    return batches


_link_guard = threading.Lock()
_link_state: dict[str, Any] = {
    "ok": None,
    "detail": "",
    "checked_at": "",
    "queue_files": None,
    "queue_bytes": None,
    "logical_bytes": None,
    "local_bytes": None,
}
_link_probe_backup_root = DEFAULT_BACKUP_ROOT
_link_lock_fh: Any = None
_queue_snapshot_cache: tuple[float, str, dict[str, int]] | None = None
QUEUE_SNAPSHOT_CACHE_SEC = 25.0


def backup_local_queue_snapshot(
    root: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, int]:
    """Files in BACKUP that are not yet dataless (logical size)."""
    base = (root or _link_probe_backup_root).resolve()
    base_s = str(base)
    global _queue_snapshot_cache
    now = time.time()
    if not force and _queue_snapshot_cache is not None:
        cached_at, cached_root, data = _queue_snapshot_cache
        if cached_root == base_s and now - cached_at < QUEUE_SNAPSHOT_CACHE_SEC:
            return dict(data)
    if not base.is_dir():
        return {"files": 0, "bytes": 0}
    files = 0
    bytes_total = 0
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        for name in filenames:
            if should_skip_name(name, is_dir=False) or name.endswith(PARTIAL_TAG):
                continue
            path = Path(dirpath) / name
            try:
                if is_dataless(path):
                    continue
                st = os.stat(path)
            except OSError:
                continue
            files += 1
            bytes_total += st.st_size
    out = {"files": files, "bytes": bytes_total}
    _queue_snapshot_cache = (now, base_s, out)
    return dict(out)


def _fmt_bytes(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            if unit in ("GB", "TB"):
                return f"{v:.2f} {unit}"
            return f"{int(v)} {unit}"
        v /= 1024
    return str(n)


def _icloud_detail(ok: bool, text: str) -> str:
    parts = text.split()
    if ok and len(parts) >= 2 and parts[0].isdigit() and parts[1] == "bytes":
        return "свободно " + _fmt_bytes(int(parts[0]))
    low = text.lower()
    if (
        "сетевое соединение потеряно" in low
        or "network failure" in low
        or "offline" in low
        or "not connected" in low
        or "unreachable" in low
    ):
        return "сетевое соединение потеряно"
    if "timed out" in low or "timeout" in low or "таймаут" in low:
        return "нет ответа, таймаут"
    if not text:
        return "есть связь" if ok else "iCloud недоступен"
    if "ckerror" in low:
        return "iCloud недоступен"
    return text[:160]


def icloud_link_snapshot() -> dict[str, Any]:
    with _link_guard:
        state = dict(_link_state)
    path = DEFAULT_STATE_DIR / "icloud_link.json"
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        loaded = None
    return prefer_fresh_icloud_link(state, loaded if isinstance(loaded, dict) else None)


def icloud_drive_size_snapshot(root: Path | None = None) -> dict[str, int] | None:
    """Logical size and on-disk bytes for the whole iCloud Drive folder.

    Symlinks are not followed: Desktop and Documents point outside the folder.
    """
    base = root or ICLOUD_ROOT
    if not base.is_dir():
        return None
    logical = 0
    local = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(base, followlinks=False):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                logical += st.st_size
                local += st.st_blocks * 512
    except OSError:
        return None
    return {"logical_bytes": logical, "local_bytes": local}


def _store_icloud_link(ok: bool, detail: str) -> None:
    queue = backup_local_queue_snapshot()
    measured = icloud_drive_size_snapshot()
    with _link_guard:
        logical_bytes = _link_state.get("logical_bytes")
        local_bytes = _link_state.get("local_bytes")
        if measured is not None:
            logical_bytes = measured["logical_bytes"]
            local_bytes = measured["local_bytes"]
        payload = {
            "ok": ok,
            "detail": detail,
            "checked_at": utc_now(),
            "queue_files": queue["files"],
            "queue_bytes": queue["bytes"],
            "logical_bytes": logical_bytes,
            "local_bytes": local_bytes,
        }
        note_queue_bytes(int(queue["bytes"]))
        _link_state.clear()
        _link_state.update(payload)
    path = DEFAULT_STATE_DIR / "icloud_link.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json_dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def icloud_reachable(timeout: float = 8.0) -> tuple[bool, str]:
    """True when the iCloud account answers. False on timeout or an offline error."""
    try:
        probe = subprocess.run(
            ["brctl", "quota"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        detail = "нет ответа, таймаут"
        _store_icloud_link(False, detail)
        return False, detail
    except OSError as exc:
        detail = str(exc)[:160]
        _store_icloud_link(False, detail)
        return False, detail
    text = ((probe.stdout or "") + " " + (probe.stderr or "")).strip()
    low = text.lower()
    offline = probe.returncode != 0 or any(
        word in low
        for word in (
            "offline",
            "not connected",
            "network",
            "unreachable",
            "timed out",
            "timeout",
            "connection",
        )
    )
    if offline:
        detail = _icloud_detail(False, text)
        _store_icloud_link(False, detail)
        return False, detail
    ok = ("bytes" in low or "quota" in low) or probe.returncode == 0
    detail = _icloud_detail(ok, text)
    _store_icloud_link(ok, detail)
    return ok, detail


def link_probe_loop() -> None:
    """One probe owner. A second caller exits so brctl quota is not doubled."""
    global _link_lock_fh
    lock_path = DEFAULT_STATE_DIR / "icloud_link.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    _link_lock_fh = fh
    while True:
        try:
            # Stall check first: brctl quota + BACKUP walk can block for minutes.
            snap = icloud_link_snapshot()
            qf, qb = snap.get("queue_files"), snap.get("queue_bytes")
            if qf is not None and qb is not None:
                tick_bird_stall(queue_files=int(qf or 0), queue_bytes=int(qb or 0))
            icloud_reachable()
        except Exception:
            pass
        time.sleep(CLOUD_RETRY_SEC)


def bird_stall_loop() -> None:
    """Lightweight watchdog: does not walk BACKUP or call brctl."""
    while True:
        try:
            snap = icloud_link_snapshot()
            qf, qb = snap.get("queue_files"), snap.get("queue_bytes")
            if qf is not None and qb is not None:
                tick_bird_stall(queue_files=int(qf or 0), queue_bytes=int(qb or 0))
        except Exception:
            pass
        time.sleep(UPLOAD_POLL_SEC)


def ensure_bird_stall_watch() -> None:
    """Start one daemon watchdog per process (server and upload worker)."""
    global _bird_stall_loop_started
    with _bird_stall_guard:
        if _bird_stall_loop_started:
            return
        _bird_stall_loop_started = True
    threading.Thread(
        target=bird_stall_loop, name="icloud-bird-stall", daemon=True
    ).start()


def cloud_outage(exc: BaseException) -> bool:
    text = str(exc).lower()
    if any(
        word in text
        for word in (
            "timed out",
            "timeout",
            "network",
            "offline",
            "unreachable",
            "connection",
            "icloud",
            "temporarily unavailable",
        )
    ):
        return True
    errno = getattr(exc, "errno", None)
    return errno in {60, 50, 51, 64, 65}


def poll_upload_window(
    pending: dict[Path, FileEntry],
    last_evict: dict[Path, float],
    *,
    pause_check: Callable[[], bool],
    on_settled: Callable[[Path, str, FileEntry | None], None] | None = None,
    on_link: Callable[[bool, str], None] | None = None,
    check_link: bool = True,
) -> int:
    """Stat/evict pass for in-flight files. Returns count removed from pending."""
    if pause_check():
        return 0
    if check_link:
        snap = icloud_link_snapshot()
        if snap.get("ok") is False:
            detail = str(snap.get("detail") or "iCloud недоступен")
            if on_link:
                on_link(False, detail)
            return 0
    now = time.time()
    removed = 0
    to_evict: list[Path] = []
    for path in list(pending):
        if is_dataless(path):
            entry = pending.pop(path, None)
            if on_settled:
                on_settled(path, "guaranteed", entry)
            removed += 1
            continue
        if now - last_evict.get(path, 0.0) >= EVICT_MIN_INTERVAL:
            to_evict.append(path)
    for offset in range(0, len(to_evict), EVICT_PARALLEL):
        chunk = to_evict[offset : offset + EVICT_PARALLEL]
        workers = min(EVICT_PARALLEL, len(chunk))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_try_brctl_evict, path): path for path in chunk}
            for fut in as_completed(futures):
                path = futures[fut]
                last_evict[path] = now
                try:
                    settled, stage = fut.result()
                except Exception:
                    settled, stage = False, ""
                if settled:
                    entry = pending.pop(path, None)
                    if on_settled:
                        on_settled(path, stage, entry)
                    removed += 1
    return removed


def drain_inflight(
    pending: dict[Path, FileEntry],
    last_evict: dict[Path, float],
    *,
    pause_check: Callable[[], bool],
    on_settled: Callable[[Path, str, FileEntry | None], None] | None = None,
    on_link: Callable[[bool, str], None] | None = None,
    on_tick: Callable[[int], None] | None = None,
    urgent: bool = False,
) -> None:
    """Wait until every path is dataless or timeout. Uses link snapshot, not brctl quota."""
    if not pending:
        return
    deadline = time.time() + UPLOAD_TIMEOUT_SEC
    link_up = True
    poll_sec = 0.5 if urgent else UPLOAD_POLL_SEC
    while pending:
        if pause_check():
            time.sleep(poll_sec)
            continue
        snap = icloud_link_snapshot()
        if snap.get("ok") is False:
            detail = str(snap.get("detail") or "iCloud недоступен")
            if link_up and on_link:
                on_link(False, detail)
            link_up = False
            time.sleep(CLOUD_RETRY_SEC if not urgent else 1.0)
            continue
        if not link_up and snap.get("ok") is True:
            link_up = True
            if on_link:
                on_link(True, str(snap.get("detail") or ""))
            deadline = time.time() + UPLOAD_TIMEOUT_SEC
        if time.time() > deadline:
            raise TimeoutError("iCloud upload wait timed out")
        before = len(pending)
        poll_upload_window(
            pending,
            last_evict,
            pause_check=pause_check,
            on_settled=on_settled,
            on_link=on_link,
            check_link=False,
        )
        if on_tick:
            on_tick(len(pending))
        if pending:
            if len(pending) == before:
                tick_bird_stall(
                    queue_files=int(snap.get("queue_files") or 0),
                    queue_bytes=int(snap.get("queue_bytes") or 0),
                )
            time.sleep(poll_sec if len(pending) == before else 0.0)


def transfer_rate(
    origin: int | None, done: int, total: int, elapsed_s: float
) -> dict[str, Any]:
    """Средняя скорость и оставшееся время по уже скопированным байтам."""
    if origin is None:
        return {"bps": None, "eta_s": None, "elapsed_s": 0}
    moved = max(0, done - origin)
    if elapsed_s < 2.0 or moved <= 0:
        return {"bps": None, "eta_s": None, "elapsed_s": round(elapsed_s, 1)}
    bps = moved / elapsed_s
    remain = max(0, total - done)
    return {
        "bps": round(bps, 1),
        "eta_s": round(remain / bps, 1) if bps > 0 else None,
        "elapsed_s": round(elapsed_s, 1),
    }


def wall_forecast_eta(
    copy_eta: float | None,
    upload_eta: float | None,
    *,
    copy_remain: int,
    upload_remain: int,
) -> float | None:
    """max(SSD, заливка); пока нет скорости заливки — None, если в облаке ещё есть хвост."""
    if copy_remain <= 0 and upload_remain <= 0:
        return 0.0
    if upload_remain <= 0:
        return copy_eta
    if copy_remain <= 0:
        return upload_eta
    if upload_eta is None:
        return None
    candidates = [x for x in (copy_eta, upload_eta) if x is not None]
    return max(candidates) if candidates else None


def copy_eta_seconds(copy_remain: int, copy_rate: dict[str, Any]) -> float | None:
    """SSD-stage ETA from credited remain_bytes and measured bps (not raw meter eta)."""
    if copy_remain <= 0:
        return 0.0
    bps = copy_rate.get("bps")
    if bps is not None and float(bps) > 0:
        return round(copy_remain / float(bps), 1)
    return copy_rate.get("eta_s")


def build_forecast(
    *,
    bytes_total: int,
    bytes_done: int,
    dataless_bytes: int,
    partial_progress: int,
    queue_files: int,
    copy_rate: dict[str, Any],
    upload_rate: dict[str, Any],
    yandex_reserved_bytes: int = 0,
) -> dict[str, Any]:
    copy_remain = max(0, bytes_total - bytes_done)
    icloud_plan = max(0, bytes_total - max(0, yandex_reserved_bytes))
    upload_remain = max(0, icloud_plan - dataless_bytes)
    queue_bytes = max(0, bytes_done - dataless_bytes - partial_progress)
    copy_eta = copy_eta_seconds(copy_remain, copy_rate)
    upload_eta = upload_rate.get("eta_s")
    if upload_remain <= 0:
        upload_eta = 0.0
    elif upload_rate.get("bps") is None:
        upload_eta = None
    wall_eta = wall_forecast_eta(
        copy_eta,
        upload_eta,
        copy_remain=copy_remain,
        upload_remain=upload_remain,
    )
    return {
        "ssd": {
            "remain_bytes": copy_remain,
            "bps": copy_rate.get("bps"),
            "eta_s": copy_eta,
        },
        "local_queue": {
            "files": queue_files,
            "bytes": queue_bytes,
        },
        "upload": {
            "remain_bytes": upload_remain,
            "target_bytes": icloud_plan,
            "bps": upload_rate.get("bps"),
            "eta_s": upload_eta if upload_remain > 0 else 0.0,
        },
        "wall": {"eta_s": wall_eta},
    }


def build_file_map_payload(
    *,
    state_dir: Path,
    backup_root: Path,
    scan_files: list[FileEntry] | None = None,
    phase: str = "idle",
    current_file: str = "",
) -> dict[str, Any]:
    """Same JSON as GET /api/map — for web UI and private status repo."""
    state_dir = state_dir.resolve()
    backup_root = backup_root.resolve()
    manifest_path = state_dir / "manifest.jsonl"
    inventory_path = state_dir / "inventory.jsonl"
    if scan_files:
        rows = [(e.volume, e.rel, e.size) for e in scan_files]
        from_scan = True
    else:
        rows = [(v, r, s) for v, r, s, _pkg in read_inventory(inventory_path)]
        from_scan = False
    manifest = load_manifest(manifest_path)
    manifest_by_disk: dict[tuple[str, str], str] = {}
    for mk in manifest:
        if ":" not in mk:
            continue
        vol, src = mk.split(":", 1)
        manifest_by_disk.setdefault((vol, src), mk)
        manifest_by_disk.setdefault((vol, sanitize_backup_relpath(src)), mk)

    def manifest_for_disk(volume: str, disk_rel: str) -> str | None:
        return manifest_by_disk.get((volume, disk_rel))

    storage = load_storage_locations(state_dir / STORAGE_LOCATIONS_LOG)
    aliases = load_path_aliases(state_dir / PATH_ALIASES_LOG)
    present, partials = index_backup(backup_root)
    claimed: set[str] = set()
    dest_alias: dict[str, str] = {}
    for volume, rel, size in rows:
        actual = bind_present_dest(volume, rel, size, present, backup_root)
        if not actual:
            continue
        disk_key = disk_rel_key(volume, rel)
        claimed.add(actual)
        claimed.add(disk_key)
        if actual != disk_key:
            dest_alias[f"{volume}:{rel}"] = actual.split(":", 1)[1]
    current_key = ""
    current = current_file or ""
    for name, root in VOLUMES:
        prefix = str(root) + "/"
        if current.startswith(prefix):
            current_key = f"{name}:{current[len(prefix) :]}"
            break
    counts = {code: {"files": 0, "bytes": 0} for code in ("d", "p", "c", "u", "g", "x", "y")}
    grouped: dict[tuple[str, str], list[list[Any]]] = {}
    seen: set[str] = set()

    def add(volume: str, rel: str, size: int, code: str, *, store_path: str = "") -> None:
        counts[code]["files"] += 1
        counts[code]["bytes"] += size
        folder = rel.split("/", 1)[0] if "/" in rel else "·"
        block: list[Any] = [rel, size, code]
        if store_path:
            block.append(store_path)
        key = f"{volume}:{rel}"
        cloud = aliases.get(key) or dest_alias.get(key) or inventory_cloud_relpath(rel)
        if cloud != rel:
            block.append(cloud)
        grouped.setdefault((volume, folder), []).append(block)

    for volume, rel, size in rows:
        key = f"{volume}:{rel}"
        seen.add(key)
        row = manifest.get(key)
        if row and row.get("size") not in (None, size):
            row = None
        disk_key = disk_rel_key(volume, rel)
        exists, dataless, _ = map_file_observation(
            row, disk_key, present, partials
        )
        code = classify_stage(
            row,
            exists=exists,
            dataless=dataless,
            partial=disk_key in partials,
        )
        loc = storage.get(key)
        store_path = ""
        if loc and str(loc.get("store")) == "yandex":
            code = "y"
            store_path = str(loc.get("path") or "")
        add(volume, rel, size, code, store_path=store_path)

    for disk_key, path in present.items():
        if ":" not in disk_key or disk_key in claimed:
            continue
        volume, disk_rel = disk_key.split(":", 1)
        mk = manifest_for_disk(volume, disk_rel)
        if mk and mk in seen:
            continue
        display_rel = mk.split(":", 1)[1] if mk else disk_rel
        row = manifest.get(mk) if mk else manifest.get(disk_key)
        try:
            size = int((row or {}).get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not size:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
        exists, dataless, _ = map_file_observation(
            row, disk_key, present, partials
        )
        code = classify_stage(
            row,
            exists=exists,
            dataless=dataless,
            partial=disk_key in partials,
        )
        mk_key = mk or disk_key
        loc = storage.get(mk_key)
        store_path = ""
        if loc and str(loc.get("store")) == "yandex":
            code = "y"
            store_path = str(loc.get("path") or "")
        add(volume, display_rel, size, code, store_path=store_path)

    groups = []
    for (volume, folder), blocks in sorted(grouped.items()):
        blocks.sort(key=lambda b: b[0])
        groups.append(
            {
                "volume": volume,
                "folder": folder,
                "files": len(blocks),
                "bytes": sum(int(b[1]) for b in blocks),
                "blocks": blocks,
            }
        )
    stamp = "|".join(
        f"{code}:{counts[code]['files']}"
        for code in ("d", "p", "c", "u", "g", "x", "y")
    )
    stamp += f"|{len(rows)}|{phase}|{from_scan}"
    return {
        "ready": bool(rows or present),
        "scanning": phase == "scanning",
        "from_scan": from_scan,
        "current": current_key,
        "counts": counts,
        "groups": groups,
        "stamp": stamp,
        "storage_roots": {"yandex": str(YANDEX_KDATA_ROOT)},
        "storage_locations": storage,
        "path_aliases": aliases,
    }


class OffloadController:
    def __init__(self, state_dir: Path | None = None, backup_root: Path | None = None):
        self.state_dir = (state_dir or DEFAULT_STATE_DIR).resolve()
        self.backup_root = (backup_root or DEFAULT_BACKUP_ROOT).resolve()
        global _link_probe_backup_root
        _link_probe_backup_root = self.backup_root
        self.manifest_path = self.state_dir / "manifest.jsonl"
        self.inventory_path = self.state_dir / "inventory.jsonl"
        self.status_path = self.state_dir / "status.json"
        self._map_cache: dict[str, Any] | None = None
        self._map_cache_at = 0.0
        self._map_build_lock = threading.Lock()
        self._lock = threading.RLock()
        self._scan_live: dict[str, Any] | None = None
        self._last_status_flush = 0.0
        self._log_path = self.state_dir / "icloud_offload.log"
        self._pause = threading.Event()
        self._pause.set()
        self._stop = threading.Event()
        self._start = threading.Event()
        self._scan: ScanSummary | None = None
        self._log: list[str] = []
        self._errors: list[str] = []
        self._phase = "idle"
        self._message = ""
        self._activity = ""
        self._activity_base = ""
        self._activity_since = 0.0
        self._activity_log_at = 0.0
        self._current_file = ""
        self._progress = {
            "files_done": 0,
            "files_total": 0,
            "bytes_done": 0,
            "bytes_total": 0,
        }
        self._rate_origin: int | None = None
        self._rate_active_s = 0.0
        self._rate_segment_start: float | None = None
        self._rate_open = False
        self._partial_progress = 0
        self._plan_dataless_bytes = 0
        self._dataless_keys: set[str] = set()
        self._dataless_watch: dict[str, tuple[Path, int]] = {}
        self._dataless_rate_origin: int | None = None
        self._dataless_rate_active_s = 0.0
        self._dataless_rate_segment_start: float | None = None
        self._dataless_rate_open = False
        self._last_dataless_poll = 0.0
        self._batch = {"index": 0, "total": 0, "files": 0, "bytes": 0}
        self._worker: threading.Thread | None = None
        self._scan_thread: threading.Thread | None = None
        self._wait_thread: threading.Thread | None = None
        self._ready_for_copy = False
        self._auto_copy = True
        self._failed_files = 0
        self._failed_bytes = 0
        self.failed_path = self.state_dir / "failed.jsonl"
        self._cleanup_open = False
        self._cleanup_job_running = False
        self._cleanup_was_paused = False
        self._replan_after_cleanup = False
        self._volume_free = threading.Event()
        self._volume_free.set()
        threading.Thread(
            target=link_probe_loop, name="icloud-link", daemon=True
        ).start()
        ensure_bird_stall_watch()
        self._upload_watch: threading.Thread | None = None
        self._ensure_upload_watch()
        self._status_publisher = get_status_publisher(
            lambda msg: self.log(msg, flush_status=False),
            map_supplier=lambda: self.file_map(),
        )

    def log(self, msg: str, *, flush_status: bool = True) -> None:
        line = f"{datetime.now().strftime('%H:%M:%S')} {utf8_text(msg)}"
        print(line, file=sys.stderr, flush=True)
        try:
            same = self._log_path.is_file() and os.path.samefile(
                sys.stderr.fileno(), self._log_path
            )
        except OSError:
            same = False
        if not same:
            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                with self._log_path.open("a", encoding="utf-8") as lf:
                    lf.write(line + "\n")
            except OSError:
                pass
        with self._lock:
            self._log.append(line)
            if len(self._log) > 300:
                self._log = self._log[-300:]
        if flush_status:
            self.flush_status(force=False)

    def _build_status(self) -> dict[str, Any]:
        scan_payload: dict[str, Any] = {}
        if self._scan:
            scan_payload = {
                "volumes": self._scan.volumes,
                "skipped_symlinks": self._scan.skipped_symlinks,
                "skipped_other": self._scan.skipped_other,
                "files_total": len(self._scan.files),
            }
        elif self._scan_live:
            scan_payload = {"live": dict(self._scan_live)}
        if self._scan and self._scan.files:
            _plan_files, bytes_total = scan_plan_totals(self._scan.files)
        else:
            bytes_total = int(self._progress.get("bytes_total") or 0)
        dataless_for_dest = int(self._plan_dataless_bytes)
        upload_st = load_status_file(self.state_dir / "upload_status.json")
        if upload_st:
            up_prog = upload_st.get("progress") or {}
            if up_prog.get("dataless_bytes") is not None:
                dataless_for_dest = int(up_prog.get("dataless_bytes") or dataless_for_dest)
        destination = build_destination_summary(
            state_dir=self.state_dir,
            bytes_total=bytes_total,
            dataless_bytes=dataless_for_dest,
        )
        scan_keys = (
            {entry.key for entry in self._scan.files} if self._scan else None
        )
        walk_q = backup_local_queue_snapshot(self.backup_root)
        progress = apply_plan_copy_credit(
            dict(self._progress),
            state_dir=self.state_dir,
            backup_root=self.backup_root,
            inventory_keys=scan_keys,
        )
        if self._scan and self._scan.files:
            progress = apply_scan_plan_totals_to_progress(progress, self._scan.files)
        progress["queue_files"] = int(walk_q.get("files") or 0)
        progress["queue_bytes"] = int(walk_q.get("bytes") or 0)
        rate = self._rate_view()
        copy_remain = max(
            0,
            int(progress.get("bytes_total") or 0)
            - int(progress.get("bytes_done") or 0),
        )
        fixed_eta = copy_eta_seconds(copy_remain, rate)
        if fixed_eta is not None:
            rate = dict(rate)
            rate["eta_s"] = fixed_eta
        draft = {
            "phase": self._phase,
            "message": self._message,
            "activity": self._activity,
            "paused": not self._pause.is_set(),
            "scan": scan_payload,
            "progress": progress,
            "rate": rate,
            "forecast": self._forecast_view(progress=progress),
            "current_file": utf8_text(self._current_file),
            "batch": dict(self._batch),
            "disk_free_bytes": disk_free_bytes(Path("/")),
            "backup_root": str(self.backup_root),
            "log": list(self._log[-120:]),
            "errors": list(self._errors[-20:]),
            "volumes": volume_mount_status(),
            "icloud": overlay_icloud_link_queue(
                icloud_link_snapshot(),
                queue_files=int(walk_q.get("files") or 0),
                queue_bytes=int(walk_q.get("bytes") or 0),
            ),
            "ready_for_copy": self._ready_for_copy,
            "auto_copy": self._auto_copy,
            "failed": {
                "files": self._failed_files,
                "bytes": self._failed_bytes,
                "log": str(self.failed_path),
            },
            "cleanup": self._cleanup_open,
            "upload": bird_upload_view(probe_busy=False),
            "destination": destination,
            "updated_at": utc_now(),
        }
        hints = ThreadHints(
            scan_alive=(
                self._scan_thread is not None and self._scan_thread.is_alive()
            ),
            wait_ssd_alive=(
                self._wait_thread is not None and self._wait_thread.is_alive()
            ),
            copy_alive=self._worker is not None and self._worker.is_alive(),
        )
        return reconcile_offload_snapshot(draft, hints=hints)

    def flush_status(self, *, force: bool = True, min_interval: float = 0.75) -> None:
        now = time.time()
        if not force and now - self._last_status_flush < min_interval:
            return
        self._maybe_poll_dataless()
        with self._lock:
            self._last_status_flush = now
            data = self._build_status()
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(
                json_dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.status_path)
        upload_raw = load_status_file(self.state_dir / "upload_status.json")
        from icloud_status_publish import build_publish_snapshot  # noqa: PLC0415

        self._status_publisher.offer(build_publish_snapshot(data, upload_raw))

    def _write_status(self) -> None:
        self.flush_status(force=True)

    def _on_cloud_link(self, up: bool, detail: str) -> None:
        if up:
            self.log("связь с iCloud восстановлена, продолжаю копирование")
            return
        self.log(f"связь с iCloud прервана, жду восстановления: {detail}")
        self.set_phase("reconnecting", "нет связи с iCloud, жду восстановления")

    def _await_volume(self, name: str, path: Path) -> None:
        self.log(f"том {name} пропал во время копирования, жду возврата")
        self.set_phase("waiting_ssd", f"том {name} отключился, жду пока снова смонтируется")
        while not self._stop.is_set():
            if path.is_dir() and os.path.ismount(path):
                self.log(f"том {name} снова смонтирован, продолжаю")
                ensure_all_readonly(remount=True, log=self.log)
                return
            time.sleep(WAIT_SSD_POLL_SEC)

    def _await_cloud(self, why: str) -> None:
        self.log(f"{why}: жду восстановления связи с iCloud")
        self.set_phase("reconnecting", why)
        while not self._stop.is_set():
            if self._pause_check():
                time.sleep(CLOUD_RETRY_SEC)
                continue
            ok, detail = icloud_reachable()
            if ok:
                self.log("связь с iCloud восстановлена, повторяю файл")
                return
            self.log(f"всё ещё нет связи с iCloud: {detail}")
            self.set_phase("reconnecting", "нет связи с iCloud, жду восстановления")
            time.sleep(CLOUD_RETRY_SEC)

    def _reset_rate_locked(self) -> None:
        self._rate_origin = int(self._progress.get("bytes_done") or 0)
        self._rate_active_s = 0.0
        self._rate_segment_start = None
        self._rate_open = False

    def _sync_rate_clock(self, phase: str) -> None:
        now = time.monotonic()
        active = phase in RATE_ACTIVE_PHASES
        if active and not self._rate_open:
            if self._rate_origin is None:
                self._rate_origin = int(self._progress.get("bytes_done") or 0)
            self._rate_segment_start = now
            self._rate_open = True
        elif not active and self._rate_open:
            if self._rate_segment_start is not None:
                self._rate_active_s += max(0.0, now - self._rate_segment_start)
            self._rate_segment_start = None
            self._rate_open = False

    def _rate_view(self) -> dict[str, Any]:
        elapsed = self._rate_active_s
        if self._rate_open and self._rate_segment_start is not None:
            elapsed += max(0.0, time.monotonic() - self._rate_segment_start)
        return transfer_rate(
            self._rate_origin,
            int(self._progress.get("bytes_done") or 0),
            int(self._progress.get("bytes_total") or 0),
            elapsed,
        )

    def _reset_dataless_meter_locked(self) -> None:
        self._partial_progress = 0
        self._plan_dataless_bytes = 0
        self._dataless_keys.clear()
        self._dataless_watch.clear()
        self._dataless_rate_origin = None
        self._dataless_rate_active_s = 0.0
        self._dataless_rate_segment_start = None
        self._dataless_rate_open = False
        self._last_dataless_poll = 0.0

    def _seed_dataless_from_scan(self, entries: list[FileEntry]) -> None:
        for entry in entries:
            dest = dest_for(entry, self.backup_root)
            try:
                if entry.package:
                    if not dest.is_dir():
                        continue
                elif not dest.is_file():
                    continue
                if is_dataless(dest):
                    if entry.key not in self._dataless_keys:
                        self._dataless_keys.add(entry.key)
                        self._plan_dataless_bytes += entry.size
                else:
                    self._dataless_watch[entry.key] = (dest, entry.size)
            except OSError:
                continue

    def _mark_dataless_locked(self, key: str, size: int) -> None:
        if key in self._dataless_keys:
            self._dataless_watch.pop(key, None)
            return
        self._dataless_keys.add(key)
        self._plan_dataless_bytes += size
        self._dataless_watch.pop(key, None)

    def _poll_dataless_watch_locked(self) -> None:
        for key, (path, size) in list(self._dataless_watch.items()):
            try:
                if path.is_file() and is_dataless(path):
                    self._mark_dataless_locked(key, size)
            except OSError:
                continue

    def _maybe_poll_dataless(self) -> None:
        now = time.time()
        with self._lock:
            phase = self._phase
            if phase not in DATALESS_RATE_ACTIVE_PHASES:
                return
            if now - self._last_dataless_poll < DATALESS_POLL_SEC:
                return
            self._last_dataless_poll = now
            self._poll_dataless_watch_locked()

    def _dataless_meter_active(self) -> bool:
        if self._phase not in DATALESS_RATE_ACTIVE_PHASES:
            return False
        if not self._pause.is_set():
            return False
        if icloud_link_snapshot().get("ok") is False:
            return False
        return True

    def _sync_dataless_rate_clock(self) -> None:
        now = time.monotonic()
        active = self._dataless_meter_active()
        if active and not self._dataless_rate_open:
            if self._dataless_rate_origin is None:
                self._dataless_rate_origin = self._plan_dataless_bytes
            self._dataless_rate_segment_start = now
            self._dataless_rate_open = True
        elif not active and self._dataless_rate_open:
            if self._dataless_rate_segment_start is not None:
                self._dataless_rate_active_s += max(
                    0.0, now - self._dataless_rate_segment_start
                )
            self._dataless_rate_segment_start = None
            self._dataless_rate_open = False

    def _dataless_rate_view(self) -> dict[str, Any]:
        elapsed = self._dataless_rate_active_s
        if self._dataless_rate_open and self._dataless_rate_segment_start is not None:
            elapsed += max(0.0, time.monotonic() - self._dataless_rate_segment_start)
        return transfer_rate(
            self._dataless_rate_origin,
            self._plan_dataless_bytes,
            int(self._progress.get("bytes_total") or 0),
            elapsed,
        )

    def _forecast_view(
        self, progress: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            self._sync_dataless_rate_clock()
            raw_progress = dict(self._progress)
            partial = self._partial_progress
            dataless = self._plan_dataless_bytes
            copy_rate = self._rate_view()
            upload_rate = self._dataless_rate_view()
        if progress is None:
            scan_keys = (
                {entry.key for entry in self._scan.files} if self._scan else None
            )
            progress = apply_plan_copy_credit(
                raw_progress,
                state_dir=self.state_dir,
                backup_root=self.backup_root,
                inventory_keys=scan_keys,
            )
        upload_st = load_status_file(self.state_dir / "upload_status.json")
        if upload_st:
            up_prog = upload_st.get("progress") or {}
            if up_prog.get("dataless_bytes") is not None:
                dataless = int(up_prog.get("dataless_bytes") or dataless)
            up_fc = upload_st.get("forecast") or {}
            if isinstance(up_fc.get("upload"), dict):
                upload_rate = dict(up_fc["upload"])
        destination = build_destination_summary(
            state_dir=self.state_dir,
            bytes_total=int(progress.get("bytes_total") or 0),
            dataless_bytes=dataless,
        )
        y_reserved = int((destination.get("yandex") or {}).get("total_bytes") or 0)
        walked = backup_local_queue_snapshot(self.backup_root)
        walk_files = int(walked.get("files") or 0)
        walk_bytes = int(walked.get("bytes") or 0)
        fc = build_forecast(
            bytes_total=int(progress.get("bytes_total") or 0),
            bytes_done=int(progress.get("bytes_done") or 0),
            dataless_bytes=dataless,
            partial_progress=partial,
            queue_files=walk_files,
            copy_rate=copy_rate,
            upload_rate=upload_rate,
            yandex_reserved_bytes=y_reserved,
        )
        live_rate = queue_upload_rate(walk_bytes) if walk_bytes else {}
        rate_for_eta = dict(upload_rate)
        if live_rate.get("bps"):
            rate_for_eta = live_rate
        return overlay_live_backup_queue(
            fc,
            queue_files=walk_files,
            queue_bytes=walk_bytes,
            upload_rate=rate_for_eta,
        )

    def _ensure_upload_watch(self) -> None:
        if self._upload_watch and self._upload_watch.is_alive():
            return
        self._upload_watch = threading.Thread(
            target=self._upload_watch_loop,
            name="icloud-upload-watch",
            daemon=True,
        )
        self._upload_watch.start()

    def _upload_watch_loop(self) -> None:
        """Refresh done-tab message while upload worker drains the queue."""
        while True:
            try:
                with self._lock:
                    phase = self._phase
                    stop = self._stop.is_set()
                if phase != "done" or stop:
                    time.sleep(UPLOAD_POLL_SEC)
                    continue
                upload_st = load_status_file(self.state_dir / "upload_status.json")
                up_phase = str(upload_st.get("phase") or "")
                if up_phase == "done":
                    msg = "копирование с SSD и заливка в iCloud завершены"
                elif upload_st:
                    msg = str(upload_st.get("message") or "заливка — вкладка «Заливка»")
                else:
                    msg = "копирование с SSD завершено; заливка — вкладка «Заливка»"
                with self._lock:
                    if self._phase == "done":
                        self._message = msg
                self.flush_status(force=True)
            except Exception:
                pass
            time.sleep(UPLOAD_POLL_SEC)

    def set_phase(self, phase: str, message: str = "") -> None:
        with self._lock:
            self._phase = phase
            self._message = message
            self._activity = ""
            self._activity_base = ""
            self._activity_since = 0.0
            self._sync_rate_clock(phase)
            self._sync_dataless_rate_clock()
            if phase != "copying":
                self._partial_progress = 0
            self._write_status()
        if phase == "done":
            self._ensure_upload_watch()

    def note_activity(self, info: dict[str, Any]) -> None:
        op = str(info.get("op") or "работаю")
        file = str(info.get("file") or "")
        counter = str(info.get("counter") or "").strip()
        settled = int(info.get("settled") or 0)
        total = int(info.get("total") or 0)
        pending = int(info.get("pending") or 0)
        index = int(info.get("index") or 0)
        round_n = int(info.get("round") or 0)
        name = file.rsplit("/", 1)[-1] if file else ""
        if counter:
            short = f"{op}: {counter}"
            base = f"{short}, {name}" if name else short
        else:
            bits = [op]
            if total:
                bits.append(f"принято {settled} из {total}")
            if pending:
                bits.append(f"ещё на Mac {pending}")
            if index and round_n:
                bits.append(f"шаг {index}/{round_n}")
            if name:
                bits.append(name)
            base = ", ".join(bits)
            short = op
            if total:
                short = f"{op}: принято {settled}/{total}, на Mac {pending}"
        now = time.time()
        with self._lock:
            self._activity_base = base
            self._activity = base
            self._activity_since = now
            self._message = short
            if file:
                self._current_file = file
        self.flush_status(force=False)
        if now - self._activity_log_at >= 15.0:
            self._activity_log_at = now
            self.log(base, flush_status=False)

    def _pulse_activity(self, stop: threading.Event) -> None:
        while not stop.wait(2.0):
            with self._lock:
                base = self._activity_base
                since = self._activity_since
            if not base or not since:
                continue
            age = max(0, int(time.time() - since))
            with self._lock:
                self._activity = f"{base} · {age} с"
            self.flush_status(force=True)

    def read_status(self) -> dict[str, Any]:
        with self._lock:
            return self._build_status()

    def _promote_stage(
        self,
        entry: FileEntry,
        stage: str,
        manifest: dict[str, dict[str, Any]],
    ) -> None:
        promote_manifest_stage(self.manifest_path, entry, stage, manifest)
        self._map_cache = None

    def file_map(self) -> dict[str, Any]:
        ttl = 60.0
        now = time.time()
        with self._lock:
            cached = self._map_cache
            if cached and now - self._map_cache_at < ttl:
                return cached
            stale = cached
        if self._map_build_lock.acquire(blocking=False):
            try:
                now = time.time()
                with self._lock:
                    cached = self._map_cache
                    if cached and now - self._map_cache_at < ttl:
                        return cached
                data = self._build_file_map()
                with self._lock:
                    self._map_cache = data
                    self._map_cache_at = time.time()
                return data
            finally:
                self._map_build_lock.release()
        if stale is not None:
            return stale
        with self._map_build_lock:
            with self._lock:
                if self._map_cache is not None:
                    return self._map_cache
            data = self._build_file_map()
            with self._lock:
                self._map_cache = data
                self._map_cache_at = time.time()
            return data

    def _build_file_map(self) -> dict[str, Any]:
        with self._lock:
            scan = self._scan
            phase = self._phase
            current = self._current_file
            files = list(scan.files) if scan and scan.files else None
        return build_file_map_payload(
            state_dir=self.state_dir,
            backup_root=self.backup_root,
            scan_files=files,
            phase=phase,
            current_file=current,
        )

    def request_wait_for_ssd(self) -> None:
        with self._lock:
            if self._phase == "waiting_ssd" and self._wait_thread and self._wait_thread.is_alive():
                return
            if self._wait_thread and self._wait_thread.is_alive():
                return
            self._ready_for_copy = False
            self._wait_thread = threading.Thread(
                target=self._wait_for_ssd_loop, name="icloud-wait-ssd", daemon=True
            )
            self._wait_thread.start()

    def _wait_for_ssd_loop(self) -> None:
        self.set_phase(
            "waiting_ssd",
            "подключите Kingston XS2000 (тома K-DATA и K-DATA-2)",
        )
        self.log(
            "ожидание физического подключения SSD — нужны тома K-DATA и K-DATA-2"
        )
        n = 0
        while True:
            present = [
                name
                for name, path in VOLUMES
                if path.is_dir() and os.path.ismount(path)
            ]
            if present:
                with self._lock:
                    cleanup_open = self._cleanup_open
                if cleanup_open:
                    self.log("окно очистки открыто — не перевожу тома в read-only")
                    return
                self.log("SSD обнаружен: " + ", ".join(present))
                self.set_phase(
                    "scanning", "подготовка томов перед сканированием"
                )
                _ro_ok, ro_lines = ensure_all_readonly(remount=True, log=self.log)
                for line in ro_lines:
                    if "пропуск" not in line and "не смонтирован" not in line:
                        self.log(line, flush_status=False)
                with self._lock:
                    cleanup_open = self._cleanup_open
                if cleanup_open:
                    self.log("окно очистки открыто — сканирование откладываю")
                    return
                ready = usable_volume_names()
                if not ready:
                    time.sleep(2)
                    ready = usable_volume_names()
                missing = [name for name, _path in VOLUMES if name not in ready]
                self.flush_status(force=True)
                if ready:
                    if missing:
                        self.log(
                            "монтирование не удалось для "
                            + ", ".join(missing)
                            + "; продолжаю с "
                            + ", ".join(ready)
                        )
                    self.log("read-only включён — начинаю сканирование")
                    self._start_scan_thread()
                    return
                msg = "не удалось перевести тома в read-only"
                with self._lock:
                    self._errors.append(msg)
                self.set_phase("error", msg)
                return
            n += 1
            names = ", ".join(name for name, _path in VOLUMES)
            self.log(f"жду SSD… не видно: {names} (проверка #{n})")
            self.set_phase("waiting_ssd", f"жду подключения: {names}")
            time.sleep(WAIT_SSD_POLL_SEC)

    def _start_scan_thread(self) -> None:
        with self._lock:
            if self._scan_thread and self._scan_thread.is_alive():
                return
            self._scan_thread = threading.Thread(
                target=self._run_scan, name="icloud-scan", daemon=True
            )
            self._scan_thread.start()

    def request_scan(self) -> None:
        with self._lock:
            if self._cleanup_open:
                self.log("пересканирование недоступно во время окна очистки")
                return
        present = [
            name
            for name, path in VOLUMES
            if path.is_dir() and os.path.ismount(path)
        ]
        if not present:
            self.request_wait_for_ssd()
            return
        clear_scan_cache(self.state_dir)
        self._ready_for_copy = False
        self._start_scan_thread()

    def _ensure_mounts(self, *, for_copy: bool = False) -> bool:
        _ro_ok, ro_lines = ensure_all_readonly(remount=True, log=self.log)
        for line in ro_lines:
            self.log(line, flush_status=False)
        ready = usable_volume_names()
        missing = [name for name, _path in VOLUMES if name not in ready]
        self.flush_status(force=True)
        if ready:
            if missing:
                self.log(
                    "монтирование не удалось для "
                    + ", ".join(missing)
                    + "; продолжаю с "
                    + ", ".join(ready)
                )
            return True
        msg = "не смонтированы тома: " + ", ".join(missing) + " — подключите SSD"
        self.log(msg)
        if for_copy:
            with self._lock:
                self._errors.append(msg)
            self.set_phase("error", msg)
            return False
        self.request_wait_for_ssd()
        return False

    def _run_scan(self) -> None:
        with self._lock:
            self._ready_for_copy = False
            if self._phase == "waiting_ssd":
                stale_phase = True
            else:
                stale_phase = False
        if stale_phase:
            self.set_phase("scanning", "подготовка томов перед сканированием")
        if not self._ensure_mounts(for_copy=False):
            return
        scan: ScanSummary | None = load_scan_cache(self.state_dir, self.inventory_path)
        if scan is not None:
            self.set_phase("scanning", "сканирование: кэш inventory")
            self.log(
                f"сканирование из кэша: {len(scan.files)} файлов, "
                f"{sum(e.size for e in scan.files) / 1e9:.2f} GB"
            )
        else:
            self.set_phase("scanning", "сканирование томов (find, может занять время)")
            self.log("начато сканирование томов K-DATA и K-DATA-2 (find)")

        stop_hb = threading.Event()
        tick_flush_at = 0.0

        def heartbeat() -> None:
            n = 0
            while not stop_hb.wait(SCAN_HEARTBEAT_SEC):
                n += 1
                with self._lock:
                    live = dict(self._scan_live or {})
                files = live.get("files", 0)
                vol = live.get("volume", "…")
                self.log(
                    f"пульс #{n}: {vol}, найдено {files} файлов",
                    flush_status=False,
                )

        hb: threading.Thread | None = None

        def mount_check(vol: str, vol_path: Path) -> None:
            if not vol_path.is_dir() or not os.path.ismount(vol_path):
                raise OSError(f"том {vol} отключился во время сканирования")

        def tick(vol: str, files: int, nbytes: int, dirpath: str) -> None:
            nonlocal tick_flush_at
            with self._lock:
                self._scan_live = {
                    "volume": vol,
                    "files": files,
                    "bytes": nbytes,
                    "dir": dirpath,
                }
                self._message = (
                    f"{vol}: {files} файлов, {nbytes / 1e9:.2f} GB — …{dirpath[-72:]}"
                )
            now = time.time()
            if now - tick_flush_at >= SCAN_TICK_EVERY_SEC:
                tick_flush_at = now
                self.log(
                    f"scan {vol}: {files} files, {nbytes / 1e9:.2f} GB — {dirpath}",
                    flush_status=True,
                )

        if scan is None:
            hb = threading.Thread(target=heartbeat, name="icloud-scan-hb", daemon=True)
            hb.start()
            try:
                scan = scan_volumes(
                    on_volume_start=lambda v: self.log(f"том {v} …"),
                    on_tick=tick,
                    mount_check=mount_check,
                    stop=lambda: self._cleanup_open,
                )
            except ScanCancelled:
                self.log("сканирование прервано — окно очистки")
                self.set_phase("idle", "сканирование прервано")
                stop_hb.set()
                return
            except OSError as exc:
                with self._lock:
                    self._errors.append(str(exc))
                self.set_phase("error", str(exc))
                stop_hb.set()
                return
            finally:
                stop_hb.set()
        assert scan is not None
        with self._lock:
            self._scan = scan
            self._scan_live = None
            plan_files, plan_bytes = scan_plan_totals(scan.files)
            self._progress["files_total"] = plan_files
            self._progress["bytes_total"] = plan_bytes
        self.log(
            f"сканирование готово: {plan_files} файлов "
            f"({len(scan.files)} строк inventory), "
            f"{plan_bytes / 1e9:.2f} GB"
        )
        try:
            write_inventory(self.inventory_path, scan.files)
            save_scan_cache(self.state_dir, scan, self.inventory_path)
        except (OSError, UnicodeEncodeError) as exc:
            self.log(f"inventory: {exc}")
        with self._lock:
            self._ready_for_copy = True
            auto = self._auto_copy
        if auto:
            self.log("автоматическое копирование: старт K-DATA и K-DATA-2")
            self.set_phase("idle", "сканирование готово, запускаю копирование")
            self.start_copy()
            return
        self.set_phase("idle", "готово к копированию — нажмите «Начать»")

    def set_auto_copy(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._auto_copy = bool(enabled)
            self._write_status()
        self.log(
            "автоматическое копирование включено"
            if enabled
            else "автоматическое копирование выключено"
        )
        return {"ok": True, "auto_copy": bool(enabled)}

    def _record_file_failure(
        self,
        entry: FileEntry,
        exc: BaseException,
        *,
        cleanup: bool = True,
    ) -> None:
        msg = f"{type(exc).__name__}: {exc}"
        append_manifest(
            self.failed_path,
            {
                "time": utc_now(),
                "volume": entry.volume,
                "rel": entry.rel,
                "src": str(entry.src),
                "size": entry.size,
                "error": msg,
            },
        )
        if cleanup:
            dest = dest_for(entry, self.backup_root)
            dest.unlink(missing_ok=True)
            partial_for(dest).unlink(missing_ok=True)
        with self._lock:
            self._failed_files += 1
            self._failed_bytes += entry.size
        self.log(f"пропуск {entry.volume}/{entry.rel}: {msg}")

    def start_copy(self) -> dict[str, Any]:
        from icloud_upload_lifecycle import ensure_upload_worker  # noqa: PLC0415

        ensure_upload_worker(self.state_dir, backup_root=self.backup_root)
        with self._lock:
            if self._cleanup_open:
                return {"ok": False, "error": "сначала закройте окно очистки"}
        st = self.read_status()
        phase = st.get("phase", "")
        if phase == "waiting_ssd":
            return {"ok": False, "error": "жду подключения SSD — см. журнал"}
        if phase == "cleanup":
            return {"ok": False, "error": "сначала закройте окно очистки"}
        if not st.get("ready_for_copy") or phase not in (
            "done",
            "stopped",
            "error",
            "idle",
            "paused",
        ):
            if phase == "scanning":
                return {"ok": True, "message": "идёт сканирование, подождите"}
            return {"ok": False, "error": "сначала дождитесь сканирования после подключения SSD"}
        if self._worker and self._worker.is_alive():
            if phase == "scanning":
                return {"ok": True, "message": "сканирование, копирование начнётся после него"}
            if phase not in ("done", "stopped", "error", "idle", "paused"):
                return {"ok": False, "error": "уже выполняется"}
        self._stop.clear()
        self._pause.set()
        self._start.set()
        if not self._worker or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._worker_main, name="icloud-worker", daemon=True
            )
            self._worker.start()
        return {"ok": True}

    def _both_volumes_mounted(self) -> bool:
        return all(
            path.is_dir() and os.path.ismount(path) for _name, path in VOLUMES
        )

    def _replan_check(self) -> bool:
        with self._lock:
            return bool(self._replan_after_cleanup)

    def _consume_replan(self) -> bool:
        with self._lock:
            if not self._replan_after_cleanup:
                return False
            self._replan_after_cleanup = False
            return True

    def _count_vanished_not_guaranteed(
        self, old_keys: set[str], new_keys: set[str]
    ) -> int:
        manifest = load_manifest(self.manifest_path)
        present, partials = index_backup(self.backup_root)
        n = 0
        for key in old_keys - new_keys:
            volume, rel = key.split(":", 1)
            row = manifest.get(key)
            size = int((row or {}).get("size") or 0)
            disk_key = disk_rel_key(volume, rel)
            exists, dataless, _ = map_file_observation(
                row, disk_key, present, partials
            )
            code = classify_stage(
                row,
                exists=exists,
                dataless=dataless,
                partial=disk_key in partials,
            )
            if code == "g":
                continue
            n += 1
            _ = volume, rel, size
        return n

    def _drop_partials_for_missing_sources(self, scan: ScanSummary) -> int:
        on_disk = {e.key for e in scan.files}
        _present, partial_keys = index_backup(self.backup_root)
        dropped = 0
        vols = dict(VOLUMES)
        for key in partial_keys:
            if key in on_disk or ":" not in key:
                continue
            volume, rel = key.split(":", 1)
            root = vols.get(volume)
            if not root:
                continue
            dest = dest_for(
                FileEntry(volume=volume, rel=rel, src=root / rel, size=0),
                self.backup_root,
            )
            try:
                partial_for(dest).unlink(missing_ok=True)
                dropped += 1
            except OSError:
                pass
        if dropped:
            self._map_cache = None
        return dropped

    def _rescan_sync_for_cleanup(self) -> None:
        if not self._ensure_mounts(for_copy=False):
            raise OSError("тома не готовы для сканирования")
        self.set_phase("scanning", "сканирование после очистки")
        scan = scan_volumes()
        with self._lock:
            self._scan = scan
            self._scan_live = None
            plan_files, plan_bytes = scan_plan_totals(scan.files)
            self._progress["files_total"] = plan_files
            self._progress["bytes_total"] = plan_bytes
            self._ready_for_copy = True
        try:
            write_inventory(self.inventory_path, scan.files)
            save_scan_cache(self.state_dir, scan, self.inventory_path)
        except (OSError, UnicodeEncodeError) as exc:
            self.log(f"inventory: {exc}")
        self.log(
            f"сканирование после очистки: {plan_files} файлов "
            f"({len(scan.files)} строк inventory), "
            f"{plan_bytes / 1e9:.2f} GB"
        )

    def _rollback_cleanup_rw(self, mounted: list[Path]) -> None:
        for path in reversed(mounted):
            ok, msg = remount_readonly(path, log=self.log)
            self.log(msg, flush_status=False)
            if not ok:
                self.log(f"откат read-only: {path.name} не удалось", flush_status=False)
        with self._lock:
            self._cleanup_open = False
        if self._cleanup_was_paused:
            self._pause.clear()
            with self._lock:
                if self._phase not in ("cleanup",):
                    pass
                elif self._cleanup_job_running:
                    self.set_phase("paused", "на паузе")
                else:
                    self.set_phase("idle", "готово к копированию")
        else:
            self._pause.set()
            with self._lock:
                if self._cleanup_job_running:
                    self.set_phase("copying", "продолжение")
                else:
                    self.set_phase("idle", "готово к копированию")

    def set_cleanup(self, open_: bool) -> dict[str, Any]:
        if open_:
            scan_thread = None
            with self._lock:
                if self._phase == "cleanup" and self._cleanup_open:
                    return {"ok": True, "cleanup": True}
                self._cleanup_open = True
                if (
                    self._phase == "scanning"
                    and self._scan_thread is not None
                    and self._scan_thread.is_alive()
                ):
                    scan_thread = self._scan_thread
            if scan_thread is not None and scan_thread.is_alive():
                scan_thread.join(timeout=90)
                with self._lock:
                    still_scanning = self._phase == "scanning"
                if still_scanning:
                    with self._lock:
                        self._cleanup_open = False
                    return {"ok": False, "error": "не удалось прервать сканирование"}
            if not self._both_volumes_mounted():
                with self._lock:
                    self._cleanup_open = False
                msg = "нужны оба тома K-DATA и K-DATA-2"
                self.log(msg)
                return {"ok": False, "error": msg}
            with self._lock:
                phase = self._phase
                self._cleanup_job_running = (
                    phase in RUNNING_COPY_PHASES
                    or (
                        self._worker is not None
                        and self._worker.is_alive()
                        and phase not in ("idle", "done", "stopped", "error", "waiting_ssd")
                    )
                )
                self._cleanup_was_paused = not self._pause.is_set()
                self._cleanup_open = True
            self._pause.clear()
            if not self._volume_free.wait(timeout=CLEANUP_VOLUME_RELEASE_SEC):
                self.log("окно очистки: том не отпустился вовремя")
                self._rollback_cleanup_rw([])
                return {
                    "ok": False,
                    "error": "копирование не отпустило том — повторите позже",
                }
            rw_ok: list[Path] = []
            for _name, path in VOLUMES:
                ok, msg = remount_readwrite(path, log=self.log)
                self.log(msg)
                if not ok:
                    self._rollback_cleanup_rw(rw_ok)
                    return {"ok": False, "error": msg}
                rw_ok.append(path)
            self.set_phase(
                "cleanup",
                "удаляйте файлы в Finder; закончите — «Закончить очистку»",
            )
            self.log("окно очистки: тома доступны для записи")
            return {"ok": True, "cleanup": True}

        with self._lock:
            if not self._cleanup_open:
                return {"ok": False, "error": "окно очистки не открыто"}
        ro_ok, ro_lines = ensure_all_readonly(remount=True, log=self.log)
        for line in ro_lines:
            self.log(line, flush_status=False)
        if not ro_ok:
            self.log("окно очистки: не удалось вернуть read-only")
            return {"ok": False, "error": "не удалось перевести тома в read-only"}
        old_keys: set[str] = set()
        with self._lock:
            if self._scan:
                old_keys = {e.key for e in self._scan.files}
        try:
            self._rescan_sync_for_cleanup()
        except OSError as exc:
            self.log(f"окно очистки: сканирование не удалось: {exc}")
            return {"ok": False, "error": str(exc)}
        new_keys = {e.key for e in self._scan.files} if self._scan else set()
        vanished = self._count_vanished_not_guaranteed(old_keys, new_keys)
        if vanished:
            self.log(
                f"окно очистки: с SSD исчезло файлов без гарантии в iCloud: {vanished}"
            )
        if self._scan:
            dropped = self._drop_partials_for_missing_sources(self._scan)
            if dropped:
                self.log(f"окно очистки: убрал partial без исходника: {dropped}")
        with self._lock:
            self._cleanup_open = False
            job_running = self._cleanup_job_running
            was_paused = self._cleanup_was_paused
        should_resume = (
            job_running and not was_paused and not self._stop.is_set()
        )
        if should_resume:
            with self._lock:
                self._replan_after_cleanup = True
            self._pause.set()
            self.set_phase("copying", "продолжение после очистки")
            self.log("окно очистки закрыто — продолжаю выгрузку")
        elif was_paused and job_running:
            self._pause.clear()
            self.set_phase("paused", "на паузе")
            self.log("окно очистки закрыто — выгрузка на паузе")
        else:
            self._pause.set()
            self.set_phase("idle", "готово к копированию")
            self.log("окно очистки закрыто")
        return {
            "ok": True,
            "cleanup": False,
            "vanished_not_guaranteed": vanished,
        }

    def set_paused(self, paused: bool) -> dict[str, Any]:
        with self._lock:
            if self._cleanup_open:
                return {"ok": False, "error": "сначала закройте окно очистки"}
        if paused:
            self._pause.clear()
            with self._lock:
                if self._phase in ("copying",):
                    self._phase = "paused"
                    self._message = "на паузе"
                    self._sync_rate_clock("paused")
                    self._sync_dataless_rate_clock()
                    self._write_status()
        else:
            self._pause.set()
            with self._lock:
                if self._phase == "paused":
                    self._phase = "copying"
                    self._message = "продолжение"
                    self._sync_rate_clock("copying")
                    self._sync_dataless_rate_clock()
                    self._write_status()
        return {"ok": True, "paused": paused}

    def request_stop(self) -> dict[str, Any]:
        from icloud_upload_lifecycle import stop_upload_worker  # noqa: PLC0415

        self._stop.set()
        self._pause.set()
        stop_upload_worker(self.state_dir)
        return {"ok": True}

    def _pause_check(self) -> bool:
        return not self._pause.is_set()

    def _stop_check(self) -> bool:
        return self._stop.is_set()

    def _worker_main(self) -> None:
        while True:
            self._start.wait()
            self._start.clear()
            if self._stop.is_set():
                continue
            try:
                self._run_job()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append(str(exc))
                self.set_phase("error", str(exc))
                self.log(f"error: {exc}")

    def _run_job(self) -> None:
        if not self._ensure_mounts(for_copy=True):
            return
        self.backup_root.mkdir(parents=True, exist_ok=True)
        migrated = migrate_partial_cache()
        if migrated:
            self.log(f"недописанные копии перенёс в {DEFAULT_ICLOUD_CACHE_DIR}: {migrated}")
        quarantine_migrated = migrate_quarantine_to_cache()
        if quarantine_migrated:
            self.log(
                f"карантин перенёс в {QUARANTINE_LOCAL_DIR}: "
                f"{quarantine_migrated} элементов"
            )
        shelf_migrated = migrate_upload_shelf_to_cache()
        if shelf_migrated:
            self.log(
                f"полку заливки перенёс в {UPLOAD_SHELF_DIR}: {shelf_migrated} элементов"
            )
        quarantined = quarantine_icloud_partials(self.backup_root)
        if quarantined:
            self.log(f"недописанные копии убрал из iCloud Drive: {quarantined}")
        dropped = drop_sync_junk(self.backup_root)
        if dropped:
            self.log(f"служебные файлы убрал из очереди iCloud: {dropped}")
        while self._scan is None:
            if self._phase == "scanning":
                if self._stop.is_set():
                    self.set_phase("stopped", "остановлено")
                    return
                time.sleep(0.5)
                continue
            self._run_scan()
            break
        if not self._scan:
            self.set_phase("error", "нет данных сканирования")
            return
        manifest = load_manifest(self.manifest_path)
        ready = set(usable_volume_names())
        scan_files = [entry for entry in self._scan.files if entry.volume in ready]
        skipped = sorted({entry.volume for entry in self._scan.files if entry.volume not in ready})
        if skipped:
            self.log("пропуск несмонтированных томов: " + ", ".join(skipped))
        deferred: list[FileEntry] = []
        while True:
            replan = False
            if self._consume_replan():
                manifest = load_manifest(self.manifest_path)
                ready = set(usable_volume_names())
                scan_files = [
                    entry for entry in self._scan.files if entry.volume in ready
                ]
            todo: list[tuple[FileEntry, bool]] = []
            for entry in scan_files:
                if skip_backup_copy_after_upload_failure(
                    self.state_dir, entry, self.backup_root, manifest
                ):
                    continue
                dest = copy_dest_for(entry, self.backup_root)
                key = entry.key
                row = manifest.get(key)
                if (
                    dest.is_relative_to(self.backup_root)
                    and dest_matches_entry(dest, entry)
                    and not row
                ):
                    self.log(f"skip unverified dest: {entry.rel}")
                    continue
                if row and row.get("sha256") and row.get("size") == entry.size:
                    if entry.size == 0 and dest_matches_entry(dest, entry):
                        continue
                    if str(row.get("stage")) == "quarantined":
                        if dest_matches_entry(dest, entry):
                            continue
                    elif (
                        dest.is_relative_to(self.backup_root)
                        and dest.exists()
                        and is_dataless(dest)
                        and dest_matches_entry(dest, entry)
                    ):
                        continue
                    if dest_matches_entry(dest, entry):
                        todo.append((entry, False))
                        continue
                    if quarantine_has_verified_copy(entry, self.state_dir):
                        continue
                todo.append((entry, True))

            batches = plan_batches([e for e, _ in todo])
            copy_flags = {e.key: cp for e, cp in todo}
            if not batches:
                self.set_phase("done", "нечего копировать")
                return

            with self._lock:
                self._batch["total"] = len(batches)

            bytes_done_base = 0
            files_done = 0
            for entry in scan_files:
                dest = dest_for(entry, self.backup_root)
                row = manifest.get(entry.key)
                if (
                    row
                    and row.get("size") == entry.size
                    and dest_matches_entry(dest, entry)
                    and is_dataless(dest)
                ):
                    bytes_done_base += entry.size
                    files_done += 1
            with self._lock:
                self._progress["files_done"] = files_done
                self._progress["bytes_done"] = bytes_done_base
                self._reset_rate_locked()
                self._reset_dataless_meter_locked()
                self._seed_dataless_from_scan(scan_files)
                self._dataless_rate_origin = self._plan_dataless_bytes
            bytes_done_base = self._progress["bytes_done"]
            dropped: set[str] = set()
            deferred.clear()
            for bi, batch in enumerate(batches, start=1):
                if self._stop.is_set():
                    self.set_phase("stopped", "остановлено")
                    return
                batch_bytes = sum(e.size for e in batch)
                with self._lock:
                    self._batch.update(
                        {"index": bi, "files": len(batch), "bytes": batch_bytes}
                    )
                self.set_phase("copying", f"пачка {bi}/{len(batches)}")
                for entry in batch:
                    if self._replan_check():
                        replan = True
                        break
                    if self._stop.is_set():
                        self.set_phase("stopped", "остановлено")
                        return
                    if entry.volume in dropped:
                        continue
                    vol_path = dict(VOLUMES)[entry.volume]
                    if not vol_path.is_dir() or not os.path.ismount(vol_path):
                        self._await_volume(entry.volume, vol_path)
                        if self._stop.is_set():
                            self.set_phase("stopped", "остановлено")
                            return
                        continue
                    while self._pause_check():
                        with self._lock:
                            if not self._cleanup_open:
                                self.set_phase("paused", "на паузе")
                        if self._replan_check():
                            replan = True
                            break
                        if self._stop.is_set():
                            self.set_phase("stopped", "остановлено")
                            return
                        time.sleep(0.25)
                    if replan:
                        break

                    dest = copy_dest_for(entry, self.backup_root)
                    need = entry.size
                    free = disk_free_bytes(Path("/"))
                    try:
                        on_disk = dest_matches_entry(dest, entry)
                    except OSError:
                        on_disk = False
                    if not on_disk and need > max(0, free - RESERVE_BYTES):
                        self.log(
                            f"отложен, мало места: {entry.volume}/{entry.rel}"
                        )
                        deferred.append(entry)
                        continue
    
                    self._current_file = str(entry.src)
                    self.flush_status(force=False)
                    needs_copy = copy_flags.get(entry.key, True)
                    if needs_copy:
                        self.log(f"copy {entry.volume}/{entry.rel}")
                        file_base = bytes_done_base
                        last_chunk_flush = [0.0]

                        def on_chunk(written: int, file_base=file_base) -> None:
                            with self._lock:
                                self._progress["bytes_done"] = file_base + written
                                self._partial_progress = written
                            now = time.time()
                            if now - last_chunk_flush[0] >= 1.0:
                                last_chunk_flush[0] = now
                                self.flush_status(force=False)

                        digest = ""
                        copy_fn = (
                            copy_package_and_verify
                            if entry.package
                            else copy_and_verify
                        )
                        while True:
                            try:
                                digest, _ = copy_fn(
                                    entry,
                                    dest,
                                    pause_check=self._pause_check,
                                    stop_check=self._stop_check,
                                    on_chunk=on_chunk,
                                    replan_check=self._replan_check,
                                    volume_free=self._volume_free,
                                )
                                break
                            except ReplanAfterCleanup:
                                replan = True
                                break
                            except StopIteration:
                                _rmtree_safe(dest)
                                _rmtree_safe(partial_for(dest))
                                self.set_phase("stopped", "остановлено")
                                return
                            except ValueError as exc:
                                self._record_file_failure(entry, exc)
                                digest = ""
                                break
                            except OSError as exc:
                                errno = getattr(exc, "errno", None)
                                if errno == 11:
                                    time.sleep(0.5)
                                    continue
                                if cloud_outage(exc) or errno == 6:
                                    self._await_volume(entry.volume, vol_path)
                                    if self._stop.is_set():
                                        self.set_phase("stopped", "остановлено")
                                        return
                                    continue
                                self._record_file_failure(entry, exc)
                                digest = ""
                                break
                    else:
                        self.log(f"verify only {entry.volume}/{entry.rel}")
                        self._promote_stage(entry, "copied", manifest)
                        digest = "ok"

                    if replan:
                        break
                    if needs_copy and not digest:
                        continue
                    if needs_copy:
                        stage = (
                            "quarantined"
                            if dest.is_relative_to(QUARANTINE_LOCAL_DIR)
                            else "copied"
                        )
                        row = {
                            "key": entry.key,
                            "volume": entry.volume,
                            "rel": entry.rel,
                            "size": entry.size,
                            "sha256": digest,
                            "stage": stage,
                            "verified_at": utc_now(),
                        }
                        append_manifest(self.manifest_path, row)
                        manifest[entry.key] = row
                        if stage == "quarantined":
                            append_quarantine_record(self.state_dir, entry, dest)
                            record_upload_failure(
                                self.state_dir,
                                entry,
                                "копия в карантине вне iCloud Drive",
                                where=str(dest),
                            )

                    with self._lock:
                        self._progress["files_done"] += 1
                        bytes_done_base += entry.size
                        self._progress["bytes_done"] = bytes_done_base
                        self._partial_progress = 0
                        try:
                            if (
                                dest.is_relative_to(self.backup_root)
                                and dest.exists()
                                and is_dataless(dest)
                            ):
                                self._mark_dataless_locked(entry.key, entry.size)
                            elif dest.is_relative_to(self.backup_root) and dest.exists():
                                self._dataless_watch[entry.key] = (dest, entry.size)
                        except OSError:
                            pass
                    self.flush_status(force=False)

                if replan:
                    break

                if self._replan_check():
                    self._consume_replan()
                    replan = True
                    break
                if self._consume_replan():
                    replan = True
                    break
            if replan:
                continue
            break

        if deferred:
            sig = tuple(entry.key for entry in deferred)
            if sig == getattr(self, "_defer_sig", None):
                free = disk_free_bytes(Path("/"))
                for entry in deferred:
                    self._record_file_failure(
                        entry,
                        OSError(
                            f"мало места: нужно {entry.size} байт, свободно {free}"
                        ),
                        cleanup=False,
                    )
            else:
                self._defer_sig = sig
                self.log(f"следующий проход, не влезло файлов: {len(deferred)}")
                self._start.set()
                return
        else:
            self._defer_sig = None

        self._current_file = ""
        with self._lock:
            self._ready_for_copy = True
            failed_n = self._failed_files
        done_msg = "копирование с SSD завершено; заливка — вкладка «Заливка»"
        if failed_n:
            done_msg += f", не скопировано файлов: {failed_n}"
        self.set_phase("done", done_msg)
