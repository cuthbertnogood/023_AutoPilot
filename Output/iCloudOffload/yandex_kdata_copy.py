#!/usr/bin/env python3
"""Copy iCloud upload-failure backlog to Yandex Disk BACKUP/k-data."""

from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

DEST_ROOT = Path("/Users/cuthbert/Yandex.Disk.localized/BACKUP/k-data")
STATE = Path(__file__).resolve().parents[0]
LOG = STATE / "yandex_kdata_manifest.jsonl"
UPLOAD_FAILED = STATE / "upload_failed.jsonl"

BACKUP = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2"
Q = Path.home() / "Library/Caches/023_AutoPilot/icloud/quarantine_local"
SHELF = Path.home() / "Library/Caches/023_AutoPilot/icloud/upload_shelf"
VOLUMES = {"K-DATA": Path("/Volumes/K-DATA"), "K-DATA-2": Path("/Volumes/K-DATA-2")}

EXTRA = [
    (
        "K-DATA-2",
        "Distrib/Archi/Archi-Win64-Setup-5.3.0.exe",
        "quarantine only (repair audit)",
    ),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def best_source(volume: str, rel: str, *, hint: str | None, size: int) -> Path | None:
    if hint:
        p = Path(hint)
        try:
            if p.is_file() and p.stat().st_size == size:
                return p
        except OSError:
            pass
    order = [VOLUMES.get(volume), SHELF / volume, Q / volume, BACKUP / volume]
    for root in order:
        if root is None:
            continue
        p = root / rel
        try:
            if p.is_file() and p.stat().st_size == size:
                return p
        except OSError:
            continue
    return None


def load_items() -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for line in UPLOAD_FAILED.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        key = f"{r['volume']}:{r['rel']}"
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    for volume, rel, reason in EXTRA:
        key = f"{volume}:{rel}"
        if key in seen:
            continue
        seen.add(key)
        size = 0
        src = best_source(volume, rel, hint=None, size=0)
        if src is None:
            for root in [VOLUMES[volume], Q / volume, SHELF / volume]:
                p = root / rel
                if p.is_file():
                    src = p
                    size = p.stat().st_size
                    break
        else:
            size = src.stat().st_size
        if src is None:
            continue
        out.append(
            {
                "volume": volume,
                "rel": rel,
                "size": size,
                "reason": reason,
                "where": str(src),
            }
        )
    out.sort(key=lambda r: int(r.get("size") or 0))
    return out


def append_log(row: dict) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def copy_one(entry: dict) -> str:
    volume = str(entry["volume"])
    rel = str(entry["rel"])
    size = int(entry.get("size") or 0)
    src = best_source(volume, rel, hint=entry.get("where"), size=size)
    if src is None:
        return "no_source"
    dest = DEST_ROOT / volume / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == size:
        return "skipped_exists"
    free = shutil.disk_usage(DEST_ROOT).free
    need = size + 512 * 1024 * 1024  # headroom
    if free < need:
        return f"no_space_need_{size}_free_{free}"
    tmp = dest.with_suffix(dest.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    shutil.copy2(src, tmp)
    if tmp.stat().st_size != size:
        tmp.unlink(missing_ok=True)
        return "size_mismatch_after_copy"
    tmp.replace(dest)
    return "copied"


def main() -> int:
    items = load_items()
    total = sum(int(x.get("size") or 0) for x in items)
    print(f"plan: {len(items)} files, {total/1e9:.2f} GB -> {DEST_ROOT}", flush=True)
    ok = fail = skip = 0
    for entry in items:
        key = f"{entry['volume']}:{entry['rel']}"
        status = copy_one(entry)
        row = {
            "time": utc_now(),
            "key": key,
            "status": status,
            "size": entry.get("size"),
            "reason": entry.get("reason"),
            "src": entry.get("where"),
        }
        append_log(row)
        print(f"{status}: {key}", flush=True)
        if status == "copied":
            ok += 1
        elif status == "skipped_exists":
            skip += 1
        else:
            fail += 1
            if status.startswith("no_space"):
                print("stopping: not enough local disk for Yandex cache", flush=True)
                break
    print(f"done copied={ok} skipped={skip} failed={fail}", flush=True)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())