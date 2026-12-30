"""Bench4 paths, status.json, and cache layout."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from autopilot.io_util import atomic_write_json
from autopilot_paths import bench_cache_root, configured_media_root, sd_card_mount

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_BENCH4_DIR = ROOT / "Output" / "Bench4"
DEFAULT_PORT = 8795


def bench4_cache_root() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH4_CACHE_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    return bench_cache_root() / "bench4"


def bench4_staged_dir() -> Path:
    return bench4_cache_root() / "staged"


def bench4_work_dir() -> Path:
    return bench4_cache_root() / "work"


def bench4_pass_dir() -> Path:
    return bench4_work_dir() / "pass"


def bench4_publish_on_media() -> Path:
    return configured_media_root() / "bench4"


def status_path() -> Path:
    return OUTPUT_BENCH4_DIR / "status.json"


def write_status(doc: dict[str, Any]) -> None:
    OUTPUT_BENCH4_DIR.mkdir(parents=True, exist_ok=True)
    doc["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    atomic_write_json(status_path(), doc)


def append_run_log(line: str) -> None:
    OUTPUT_BENCH4_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_BENCH4_DIR / "bench4_run.log"
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{ts} {line}\n")


def write_results(doc: dict[str, Any]) -> Path:
    OUTPUT_BENCH4_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_BENCH4_DIR / "results_latest.json"
    atomic_write_json(path, doc)
    return path


def sd_disk_id() -> str:
    from bench_host_stats import iostat_disk_for_path

    return iostat_disk_for_path(Path(sd_card_mount()))


def internal_disk_id() -> str:
    from bench_host_stats import iostat_disk_for_path

    return iostat_disk_for_path(bench4_cache_root())