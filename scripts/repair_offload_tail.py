#!/usr/bin/env python3
"""Copy tail inventory (only-SSD / unverified) into iCloud with normalized cloud paths."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    DEFAULT_STATE_DIR,
    FileEntry,
    VOLUMES,
    append_manifest,
    classify_stage,
    copy_and_verify,
    copy_package_and_verify,
    sha256_file,
    sha256_tree,
    dest_for,
    dest_matches_entry,
    dest_observation,
    locate_dest,
    has_yandex_anchor,
    inventory_cloud_relpath,
    load_manifest,
    load_storage_locations,
    partial_for,
    read_inventory,
    record_path_alias,
    remove_upload_failure_key,
    skip_backup_copy_after_upload_failure,
    upload_failure_keys,
    STORAGE_LOCATIONS_LOG,
    utc_now,
)


def tail_entries(state_dir: Path) -> list[tuple[str, str, int, bool, str]]:
    """(volume, rel, size, package, reason) needing repair."""
    inv = read_inventory(state_dir / "inventory.jsonl")
    manifest = load_manifest(state_dir / "manifest.jsonl")
    storage = load_storage_locations(state_dir / STORAGE_LOCATIONS_LOG)
    backup = DEFAULT_BACKUP_ROOT
    manifest = manifest
    out: list[tuple[str, str, int, bool, str]] = []
    fail = upload_failure_keys(state_dir)
    vols = dict(VOLUMES)

    for volume, rel, size, pkg in inv:
        key = f"{volume}:{rel}"
        row = manifest.get(key)
        entry_probe = FileEntry(
            volume=volume, rel=rel, src=vols[volume] / rel, size=size, package=pkg
        )
        dest = locate_dest(entry_probe, backup)
        partial = partial_for(dest).is_file()
        ex, dl, _ = dest_observation(dest)
        code = classify_stage(row, exists=ex, dataless=dl, partial=partial)
        if (
            code in ("d", "x")
            and row
            and row.get("sha256")
            and row.get("stage") in ("copied", "uploaded", "guaranteed")
            and (dl or not ex)
            and dest.parent.is_dir()
        ):
            continue
        loc = storage.get(key)
        if loc and str(loc.get("store")) == "yandex" and code != "g":
            continue
        if has_yandex_anchor(volume, rel, size):
            continue
        if code == "g":
            continue
        reason = ""
        if skip_backup_copy_after_upload_failure(
            state_dir, entry_probe, backup, manifest
        ):
            if has_yandex_anchor(volume, rel, size):
                continue
            if key not in fail:
                continue
            reason = "retry_after_failure"
        elif not ex and not row:
            reason = "need_copy"
        elif ex and dest_matches_entry(dest, FileEntry(volume=volume, rel=rel, src=vols[volume]/rel, size=size, package=pkg)) and not row:
            reason = "verify_manifest"
        elif code in ("d", "x"):
            reason = f"state_{code}"
        else:
            continue
        if reason:
            out.append((volume, rel, size, pkg, reason))
    return out


def repair_entry(
    state_dir: Path,
    volume: str,
    rel: str,
    size: int,
    package: bool,
    *,
    dry_run: bool,
) -> str:
    vols = dict(VOLUMES)
    root = vols.get(volume)
    if not root:
        return "no_volume"
    src = root / rel
    if package and not src.is_dir():
        return "no_source"
    if not package and not src.is_file():
        return "no_source"
    entry = FileEntry(volume=volume, rel=rel, src=src, size=size, package=package)
    dest = locate_dest(entry, DEFAULT_BACKUP_ROOT)
    canonical = dest_for(entry, DEFAULT_BACKUP_ROOT)
    cloud_rel = inventory_cloud_relpath(rel)
    if dry_run:
        return f"dry-run -> {cloud_rel}"

    remove_upload_failure_key(state_dir, volume, rel)
    manifest = load_manifest(state_dir / "manifest.jsonl")
    row = manifest.get(entry.key)
    if dest_matches_entry(dest, entry) and row and row.get("sha256"):
        record_path_alias(state_dir, volume, rel, cloud_rel)
        return "already_ok"

    if dest_matches_entry(dest, entry) and not row:
        digest = (
            sha256_tree(entry.src)
            if package
            else sha256_file(entry.src)
        )
        row = {
            "key": entry.key,
            "volume": volume,
            "rel": rel,
            "cloud_rel": cloud_rel,
            "size": size,
            "sha256": digest,
            "stage": "copied",
            "verified_at": utc_now(),
        }
        append_manifest(state_dir / "manifest.jsonl", row)
        record_path_alias(state_dir, volume, rel, cloud_rel)
        return "manifested"

    copy_target = canonical
    if copy_target.exists() and not manifest.get(entry.key):
        try:
            if copy_target.is_dir():
                import shutil

                shutil.rmtree(copy_target)
            else:
                copy_target.unlink(missing_ok=True)
        except OSError:
            return "bad_dest"

    copy_fn = copy_package_and_verify if package else copy_and_verify
    digest, _ = copy_fn(
        entry,
        copy_target,
        pause_check=lambda: False,
        stop_check=lambda: False,
    )
    row = {
        "key": entry.key,
        "volume": volume,
        "rel": rel,
        "cloud_rel": cloud_rel,
        "size": size,
        "sha256": digest,
        "stage": "copied",
        "verified_at": utc_now(),
    }
    append_manifest(state_dir / "manifest.jsonl", row)
    record_path_alias(state_dir, volume, rel, cloud_rel)
    return "copied"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    pending = tail_entries(args.state_dir)
    if not pending:
        print("tail: нечего чинить")
        return 0
    print(f"tail: {len(pending)} файлов")
    ok = 0
    for volume, rel, size, pkg, reason in pending:
        try:
            res = repair_entry(
                args.state_dir, volume, rel, size, pkg, dry_run=args.dry_run
            )
            print(f"  [{reason}] {volume}:{rel[:70]}… -> {res}")
            if res in ("copied", "already_ok", "manifested") or res.startswith("dry-run"):
                ok += 1
        except Exception as exc:
            print(f"  FAIL {volume}:{rel[:50]}: {exc}")
    print(f"tail: готово {ok}/{len(pending)}")
    return 0 if ok == len(pending) else 1


if __name__ == "__main__":
    raise SystemExit(main())