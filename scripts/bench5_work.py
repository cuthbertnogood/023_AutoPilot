"""Bench5 paths, status.json, copy helpers, and harvest pause rules."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from autopilot.io_util import atomic_write_json
from autopilot_paths import bench_cache_root, configured_media_root, sd_card_mount
from bench_host_stats import iostat_disk_for_path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_BENCH5_DIR = ROOT / "Output" / "Bench5"
DEFAULT_PORT = 8796
DATA_RESERVE_GIB = 25.0
BUFFER_CAP_D_GIB = 4.0
COPY_CHUNK = 8 * 1024 * 1024
PROBE_WRITE_GIB = 1.0


def bench5_cache_root() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH5_CACHE_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    return bench_cache_root() / "bench5"


def bench5_spill_dir() -> Path:
    return bench5_cache_root() / "spill"


def bench5_staged_dir() -> Path:
    return bench5_cache_root() / "staged"


def bench5_publish_on_media() -> Path:
    return configured_media_root() / "bench5"


def bench5_originals_dir() -> Path:
    return bench5_publish_on_media() / "originals"


def bench5_encode_dir() -> Path:
    return bench5_publish_on_media() / "work"


def status_path() -> Path:
    return OUTPUT_BENCH5_DIR / "status.json"


def write_status(doc: dict[str, Any]) -> None:
    OUTPUT_BENCH5_DIR.mkdir(parents=True, exist_ok=True)
    doc["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path = status_path()
    tmp = path.with_name(f"status.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(
        __import__("json").dumps(doc, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def append_run_log(line: str) -> None:
    OUTPUT_BENCH5_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_BENCH5_DIR / "bench5_run.log"
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{ts} {line}\n")


def write_results(doc: dict[str, Any]) -> Path:
    OUTPUT_BENCH5_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_BENCH5_DIR / "results_latest.json"
    atomic_write_json(path, doc)
    return path


def sd_disk_id() -> str:
    return iostat_disk_for_path(Path(sd_card_mount()))


def internal_disk_id() -> str:
    return iostat_disk_for_path(bench5_cache_root())


def kingston_disk_id() -> str:
    return iostat_disk_for_path(configured_media_root())


def pause_reason(
    buffer_bytes: int,
    cap_bytes: int | None,
    data_free_bytes: int,
    reserve_bytes: int,
) -> str | None:
    if cap_bytes is not None and buffer_bytes >= cap_bytes:
        return "buffer_cap"
    if data_free_bytes < reserve_bytes:
        return "data_reserve"
    return None


def volume_info(path: Path) -> dict[str, Any]:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return {
            "path": str(path),
            "mounted": False,
            "free_gb": None,
            "total_gb": None,
            "used_gb": None,
            "used_pct": None,
            "free_bytes": 0,
        }
    total = u.total
    free = u.free
    used = total - free
    return {
        "path": str(path),
        "mounted": path.is_dir(),
        "free_gb": round(free / 1024**3, 2),
        "total_gb": round(total / 1024**3, 2),
        "used_gb": round(used / 1024**3, 2),
        "used_pct": round(used / total * 100, 1) if total else 0,
        "free_bytes": free,
    }


def dir_usage(path: Path) -> tuple[int, int]:
    n = 0
    b = 0
    if not path.is_dir():
        return 0, 0
    for f in path.rglob("*"):
        if f.is_file() and not f.name.startswith("."):
            n += 1
            try:
                b += f.stat().st_size
            except OSError:
                continue
    return n, b


def volume_row(
    key: str,
    mount: Path,
    bench_dir: Path,
    label: str,
) -> dict[str, Any]:
    info = volume_info(mount)
    files, bytes_ = dir_usage(bench_dir)
    return {
        "key": key,
        "label": label,
        "mount": str(mount),
        "bench_dir": str(bench_dir),
        "files": files,
        "bytes": bytes_,
        **info,
    }


def mb_s(nbytes: int, wall_s: float) -> float:
    if wall_s <= 0:
        return 0.0
    return round((nbytes / (1024**2)) / wall_s, 2)


def copy_file_counted(
    src: Path,
    dst: Path,
    *,
    chunk: int = COPY_CHUNK,
    fsync: bool = True,
    on_progress: Callable[[int, int, float], None] | None = None,
) -> dict[str, Any]:
    if not src.is_file():
        raise FileNotFoundError(src)
    size = src.stat().st_size
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    done = 0
    t0 = time.perf_counter()
    last_cb = 0.0
    with src.open("rb") as inf, tmp.open("wb") as outf:
        while True:
            block = inf.read(chunk)
            if not block:
                break
            outf.write(block)
            done += len(block)
            elapsed = time.perf_counter() - t0
            if on_progress and elapsed - last_cb >= 0.5:
                on_progress(done, size, elapsed)
                last_cb = elapsed
        outf.flush()
        if fsync:
            os.fsync(outf.fileno())
    tmp.replace(dst)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    wall = time.perf_counter() - t0
    if on_progress:
        on_progress(size, size, wall)
    return {
        "name": src.name,
        "bytes": size,
        "copy_s": round(wall, 3),
        "mb_s": mb_s(size, wall),
        "src": str(src),
        "dst": str(dst),
    }


class Bench5State:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.doc: dict[str, Any] = {
            "phase": "init",
            "pass_id": "bench5",
            "clips": [],
            "volumes": [],
            "harvest_runs": [],
            "segments": [],
            "events": [],
            "card_ejectable": False,
        }

    def event(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            events = list(self.doc.get("events") or [])
            events.append({"t": ts, "msg": msg})
            self.doc["events"] = events[-80:]
            print(msg, flush=True)
            append_run_log(msg)
            write_status(self.doc)

    def flush(self) -> None:
        with self._lock:
            write_status(self.doc)
