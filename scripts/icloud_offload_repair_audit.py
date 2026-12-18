#!/usr/bin/env python3
"""Audit iCloud offload repair signals: manifest vs quarantine, failures."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE = ROOT / "Output/iCloudOffload"
MIN_BYTES = 100 * 1024 * 1024


def load_manifest_latest(path: Path) -> dict[str, dict]:
    latest: dict[str, dict] = {}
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


def ssd_repull_risks(
    manifest: dict[str, dict],
    backup_root: Path,
    qroot: Path,
) -> list[dict]:
    """Manifest says done, but bytes only in quarantine — copy job will repull SSD."""
    out: list[dict] = []
    done_stages = {"copied", "uploaded", "guaranteed", "quarantined"}
    for key, row in manifest.items():
        if str(row.get("stage")) not in done_stages:
            continue
        size = int(row.get("size") or 0)
        if ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        qpath = qroot / vol / rel
        bpath = backup_root / vol / rel
        try:
            q_ok = qpath.is_file() and qpath.stat().st_size == size
        except OSError:
            q_ok = False
        try:
            b_ok = bpath.is_file() and bpath.stat().st_size == size
        except OSError:
            b_ok = False
        if bpath.is_file() and is_dataless_path(bpath):
            b_ok = True  # dataless counts as satisfied for copy planner
        if q_ok and not b_ok:
            out.append(
                {
                    "key": key,
                    "size": size,
                    "stage": row.get("stage"),
                    "quarantine_path": str(qpath),
                    "risk": "copy_job_will_repull_from_ssd",
                }
            )
    out.sort(key=lambda r: r["size"], reverse=True)
    return out


def is_dataless_path(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    # SF_DATALESS on macOS
    return getattr(st, "st_flags", 0) & 0x40000000 != 0


def quarantine_mismatches(
    manifest: dict[str, dict],
    backup_root: Path,
    qroot: Path,
    *,
    min_bytes: int = MIN_BYTES,
) -> list[dict]:
    out: list[dict] = []
    for key, row in manifest.items():
        if str(row.get("stage")) != "copied":
            continue
        size = int(row.get("size") or 0)
        if size < min_bytes:
            continue
        if ":" not in key:
            continue
        vol, rel = key.split(":", 1)
        qpath = qroot / vol / rel
        bpath = backup_root / vol / rel
        try:
            q_ok = qpath.is_file() and qpath.stat().st_size == size
        except OSError:
            q_ok = False
        try:
            b_ok = bpath.is_file() and bpath.stat().st_size == size
        except OSError:
            b_ok = False
        if q_ok and not b_ok:
            out.append(
                {
                    "key": key,
                    "size": size,
                    "stage": row.get("stage"),
                    "quarantine_path": str(qpath),
                    "risk": "copy_job_may_repull_from_ssd",
                }
            )
    out.sort(key=lambda r: r["size"], reverse=True)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    p.add_argument(
        "--backup-root",
        type=Path,
        default=Path.home()
        / "Library/Mobile Documents/com~apple~CloudDocs/BACKUP_V2",
    )
    p.add_argument("--json", action="store_true", help="machine-readable summary")
    args = p.parse_args()
    sd = args.state_dir.resolve()
    manifest = load_manifest_latest(sd / "manifest.jsonl")
    from icloud_offload_work import QUARANTINE_LOCAL_DIR

    qroot = QUARANTINE_LOCAL_DIR
    backup = args.backup_root.resolve()
    repull = ssd_repull_risks(manifest, backup, qroot)
    mismatches = quarantine_mismatches(manifest, backup, qroot)
    fail_n = 0
    fail_path = sd / "upload_failed.jsonl"
    if fail_path.is_file():
        fail_n = sum(1 for ln in fail_path.read_text().splitlines() if ln.strip())
    summary = {
        "manifest_keys": len(manifest),
        "ssd_repull_risks": len(repull),
        "large_copied_quarantine_only": len(mismatches),
        "upload_failed_log_lines": fail_n,
        "repull_risks": repull,
        "mismatches": mismatches,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    print(f"manifest keys: {summary['manifest_keys']}")
    print(f"SSD re-pull risks (quarantine only): {len(repull)}")
    print(f"large copied but only in quarantine: {len(mismatches)}")
    for row in repull[:20]:
        print(f"  [{row['stage']}] {row['key']}  ({row['size']/1e9:.2f} GB)")
    print(f"upload_failed.jsonl lines: {fail_n}")
    for row in mismatches:
        print(f"  {row['key']}  ({row['size']/1e9:.2f} GB)")


if __name__ == "__main__":
    main()