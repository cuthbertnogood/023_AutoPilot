"""Yandex failure mirror and cloud anchor behavior."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    FileEntry,
    QUARANTINE_LOCAL_DIR,
    UPLOAD_SHELF_DIR,
    append_manifest,
    apply_manifest_copy_credit,
    apply_plan_copy_credit,
    apply_yandex_ssd_credit,
    build_upload_failures_payload,
    build_destination_summary,
    build_yandex_anchors_payload,
    collect_material_upload_paths,
    demote_false_guaranteed,
    load_manifest,
    record_storage_location,
    drop_mac_copies_outside_yandex,
    has_yandex_anchor,
    heal_locals_via_offload_batch,
    mirror_failed_upload_to_yandex,
    promote_yandex_anchored,
    record_upload_failure,
    restore_quarantine_locals_to_backup,
    build_local_queue_remainder_items,
    build_local_queue_remainder_items_from_keys,
    run_yandex_mirror_for_failed_uploads,
    run_yandex_mirror_local_queue_remainder,
    skip_backup_copy_after_upload_failure,
    upload_failure_keys,
    yandex_only_anchor_totals,
)


@pytest.fixture
def layout(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        state = root / "state"
        state.mkdir()
        backup = root / "backup"
        backup.mkdir()
        yandex = root / "yandex"
        yandex.mkdir()
        shelf = root / "shelf"
        quarantine = root / "quarantine"
        shelf.mkdir()
        quarantine.mkdir()
        monkeypatch.setattr(
            "icloud_offload_work.DEFAULT_STATE_DIR", state, raising=False
        )
        monkeypatch.setattr(
            "icloud_offload_work.YANDEX_KDATA_ROOT", yandex, raising=False
        )
        monkeypatch.setattr(
            "icloud_offload_work.UPLOAD_SHELF_DIR", shelf, raising=False
        )
        monkeypatch.setattr(
            "icloud_offload_work.QUARANTINE_LOCAL_DIR", quarantine, raising=False
        )
        yield {
            "state": state,
            "backup": backup,
            "yandex": yandex,
            "shelf": shelf,
            "quarantine": quarantine,
        }


def _entry(vol: str, rel: str, size: int) -> FileEntry:
    return FileEntry(volume=vol, rel=rel, src=Path("/dev/null"), size=size)


def test_promote_yandex_anchored_raises_guaranteed(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "win.vdi"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"z" * 64)
    key = "K-DATA-2:win.vdi"
    mp = state / "manifest.jsonl"
    append_manifest(
        mp,
        {
            "key": key,
            "volume": "K-DATA-2",
            "rel": "win.vdi",
            "size": 64,
            "sha256": "abc",
            "stage": "copied",
        },
    )
    shelf = layout["shelf"]
    shelf_file = shelf / "K-DATA-2" / "win.vdi"
    shelf_file.parent.mkdir(parents=True, exist_ok=True)
    shelf_file.write_bytes(b"z" * 64)
    manifest = load_manifest(mp)
    n = promote_yandex_anchored(state, backup, mp, manifest)
    assert n == 1
    manifest = load_manifest(mp)
    assert manifest[key]["stage"] == "guaranteed"
    assert not shelf_file.is_file()


def test_mirror_skipped_exists_without_source(layout):
    yandex = layout["yandex"]
    state = layout["state"]
    backup = layout["backup"]
    dest = yandex / "K-DATA-2" / "big.iso"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 100)
    item = {
        "volume": "K-DATA-2",
        "rel": "big.iso",
        "size": 100,
        "reason": "test",
    }
    status = mirror_failed_upload_to_yandex(
        state, item, backup_root=backup, dest_root=yandex
    )
    assert status == "skipped_exists"
    assert has_yandex_anchor("K-DATA-2", "big.iso", 100, dest_root=yandex)


def test_drop_mac_copies_after_anchor(layout):
    backup = layout["backup"]
    yandex = layout["yandex"]
    rel = "K-DATA-2/foo.dat"
    size = 8
    ypath = yandex / "K-DATA-2" / "foo.dat"
    ypath.parent.mkdir(parents=True)
    ypath.write_bytes(b"01234567")
    bpath = backup / "K-DATA-2" / "foo.dat"
    bpath.parent.mkdir(parents=True)
    bpath.write_bytes(b"01234567")
    spath = layout["shelf"] / "K-DATA-2" / "foo.dat"
    spath.parent.mkdir(parents=True)
    spath.write_bytes(b"01234567")
    drop_mac_copies_outside_yandex("K-DATA-2", "foo.dat", backup, size=size)
    assert not bpath.exists()
    assert not spath.exists()
    assert ypath.is_file()


def test_skip_backup_after_upload_failure_record(layout):
    state = layout["state"]
    entry = _entry("K-DATA-2", "a.bin", 4)
    record_upload_failure(state, entry, "isz=0", where="/tmp/x")
    assert "K-DATA-2:a.bin" in upload_failure_keys(state)
    assert skip_backup_copy_after_upload_failure(
        state, entry, layout["backup"], {}
    )


def test_promote_yandex_drops_local_when_already_guaranteed(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    rel_ssd = (
        "GDrive_cuthbert/WORK/Disk LIEBERT/images/katalog/Kontrol/"
        "273188_Add_MicrofacePHM&Powerface_Rus.pdf"
    )
    rel_cloud = rel_ssd.replace("PHM&Powerface", "PHM_Powerface")
    ypath = yandex / "K-DATA" / rel_cloud
    ypath.parent.mkdir(parents=True, exist_ok=True)
    ypath.write_bytes(b"x" * 100)
    bpath = backup / "K-DATA" / rel_cloud
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"x" * 100)
    key = f"K-DATA:{rel_ssd}"
    mp = state / "manifest.jsonl"
    append_manifest(
        mp,
        {
            "key": key,
            "volume": "K-DATA",
            "rel": rel_ssd,
            "size": 100,
            "sha256": "abc",
            "stage": "guaranteed",
        },
    )
    manifest = load_manifest(mp)
    n = promote_yandex_anchored(state, backup, mp, manifest)
    assert n == 0
    assert not bpath.is_file()


def test_demote_false_guaranteed_skips_yandex_anchor(layout):
    backup = layout["backup"]
    yandex = layout["yandex"]
    rel_ssd = "docs/report&A.pdf"
    rel_cloud = "docs/report_A.pdf"
    ypath = yandex / "K-DATA" / rel_cloud
    ypath.parent.mkdir(parents=True, exist_ok=True)
    ypath.write_bytes(b"z" * 10)
    bpath = backup / "K-DATA" / rel_cloud
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"z" * 10)
    key = f"K-DATA:{rel_ssd}"
    mp = layout["state"] / "manifest.jsonl"
    append_manifest(
        mp,
        {
            "key": key,
            "volume": "K-DATA",
            "rel": rel_ssd,
            "size": 10,
            "sha256": "abc",
            "stage": "guaranteed",
        },
    )
    manifest = load_manifest(mp)
    demoted = demote_false_guaranteed(backup, mp, manifest)
    assert demoted == 0
    assert manifest[key]["stage"] == "guaranteed"


def test_collect_material_skips_yandex_only_local(layout):
    backup = layout["backup"]
    yandex = layout["yandex"]
    rel_ssd = "pack/file&1.bin"
    rel_cloud = "pack/file_1.bin"
    ypath = yandex / "K-DATA" / rel_cloud
    ypath.parent.mkdir(parents=True, exist_ok=True)
    ypath.write_bytes(b"0123456789")
    bpath = backup / "K-DATA" / rel_cloud
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"0123456789")
    key = f"K-DATA:{rel_ssd}"
    mp = layout["state"] / "manifest.jsonl"
    append_manifest(
        mp,
        {
            "key": key,
            "volume": "K-DATA",
            "rel": rel_ssd,
            "size": 10,
            "sha256": "abc",
            "stage": "guaranteed",
        },
    )
    manifest = load_manifest(mp)
    paths = collect_material_upload_paths(backup, manifest)
    assert bpath not in paths


def test_heal_locals_skips_yandex_anchor(layout, monkeypatch):
    backup = layout["backup"]
    yandex = layout["yandex"]
    rel_cloud = "GDrive_cuthbert/Disk LIEBERT/k.pdf"
    ypath = yandex / "K-DATA" / rel_cloud
    ypath.parent.mkdir(parents=True, exist_ok=True)
    ypath.write_bytes(b"x" * 50)
    bpath = backup / "K-DATA" / rel_cloud
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"x" * 50)
    monkeypatch.setattr(
        "icloud_offload_work.OFFLOAD_BATCH_DIR",
        layout["state"] / "batch",
        raising=False,
    )
    healed = heal_locals_via_offload_batch(
        backup, state_dir=layout["state"], max_bytes=1_000_000
    )
    assert healed == 0
    assert bpath.is_file()


def test_has_yandex_anchor_matches_cloud_sanitized_name(layout):
    yandex = layout["yandex"]
    rel_cloud = (
        "GDrive_cuthbert/Disk LIEBERT/images/katalog/Kontrol/"
        "273188_Add_MicrofacePHM_Powerface_Rus.pdf"
    )
    rel_ssd = rel_cloud.replace("PHM_Powerface", "PHM&Powerface")
    dest = yandex / "K-DATA" / rel_cloud
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 524954)
    assert not (yandex / "K-DATA" / rel_ssd).exists()
    assert has_yandex_anchor("K-DATA", rel_ssd, 524954, dest_root=yandex)
    entry = _entry("K-DATA", rel_ssd, 524954)
    assert skip_backup_copy_after_upload_failure(
        layout["state"], entry, layout["backup"], {}
    )


def test_restore_quarantine_skips_failed_keys(layout):
    backup = layout["backup"]
    state = layout["state"]
    qroot = layout["quarantine"]
    rel_key = "K-DATA-2/sub/file.bin"
    qpath = qroot / rel_key
    qpath.parent.mkdir(parents=True)
    qpath.write_bytes(b"data")
    qlog = qroot / "quarantine.jsonl"
    qlog.write_text(
        json.dumps({"rel": rel_key, "bytes": 4, "dst": str(qpath)}) + "\n",
        encoding="utf-8",
    )
    entry = _entry("K-DATA-2", "sub/file.bin", 4)
    record_upload_failure(state, entry, "failed", where=str(qpath))
    n = restore_quarantine_locals_to_backup(backup, state)
    assert n == 0
    assert qpath.is_file()
    assert not (backup / "K-DATA-2" / "sub" / "file.bin").exists()


def test_build_failures_excludes_yandex_anchor(layout, monkeypatch):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "anchored.bin"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"zz")
    entry = _entry("K-DATA-2", "anchored.bin", 2)
    record_upload_failure(state, entry, "timeout")
    monkeypatch.setattr(
        "icloud_offload_work.icloud_reachable",
        lambda timeout=3.0: (False, "down"),
    )
    payload = build_upload_failures_payload(state, backup)
    keys = {i["key"] for i in payload["items"]}
    assert "K-DATA-2:anchored.bin" not in keys


def test_yandex_anchors_payload(layout):
    state = layout["state"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "anchored.bin"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"abcd")
    record_storage_location(
        state,
        key="K-DATA-2:anchored.bin",
        store="yandex",
        path=str(dest),
        size=4,
        note="test",
    )
    payload = build_yandex_anchors_payload(state)
    assert payload["files"] == 1
    assert payload["bytes"] == 4
    assert payload["items"][0]["restore_to_ssd"] == "/Volumes/K-DATA-2/anchored.bin"


def test_run_mirror_skips_copy_when_link_down(layout, monkeypatch):
    state = layout["state"]
    backup = layout["backup"]
    entry = _entry("K-DATA-2", "need_copy.bin", 5)
    record_upload_failure(state, entry, "fail")
    monkeypatch.setattr(
        "icloud_offload_work.icloud_reachable",
        lambda timeout=3.0: (False, "down"),
    )
    summary = run_yandex_mirror_for_failed_uploads(state, backup)
    assert summary["copied"] == 0
    assert summary["failed"] == 0
    assert summary["planned_files"] == 1


def test_local_queue_remainder_skips_guaranteed_and_anchor(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    mp = state / "manifest.jsonl"
    gpath = backup / "K-DATA-2" / "done.bin"
    gpath.parent.mkdir(parents=True, exist_ok=True)
    gpath.write_bytes(b"g")
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:done.bin",
            "volume": "K-DATA-2",
            "rel": "done.bin",
            "size": 1,
            "sha256": "a" * 64,
            "stage": "guaranteed",
        },
    )
    ydest = yandex / "K-DATA-2" / "anchored.bin"
    ydest.parent.mkdir(parents=True, exist_ok=True)
    ydest.write_bytes(b"z")
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:anchored.bin",
            "volume": "K-DATA-2",
            "rel": "anchored.bin",
            "size": 1,
            "sha256": "b" * 64,
            "stage": "copied",
        },
    )
    record_storage_location(
        state,
        key="K-DATA-2:anchored.bin",
        store="yandex",
        path=str(ydest),
        size=1,
        note="test",
    )
    manifest = load_manifest(mp)
    items = build_local_queue_remainder_items(backup, manifest)
    keys = {i["key"] for i in items}
    assert "K-DATA-2:done.bin" not in keys
    assert "K-DATA-2:anchored.bin" not in keys


def test_local_queue_min_bytes_and_include_guaranteed(layout):
    state = layout["state"]
    backup = layout["backup"]
    mp = state / "manifest.jsonl"
    small = backup / "K-DATA-2" / "small.bin"
    large = backup / "K-DATA-2" / "big.iso"
    small.parent.mkdir(parents=True, exist_ok=True)
    small.write_bytes(b"s" * 8)
    large.write_bytes(b"L" * 64)
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:small.bin",
            "volume": "K-DATA-2",
            "rel": "small.bin",
            "size": 8,
            "sha256": "d" * 64,
            "stage": "copied",
        },
    )
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:big.iso",
            "volume": "K-DATA-2",
            "rel": "big.iso",
            "size": 64,
            "sha256": "e" * 64,
            "stage": "guaranteed",
        },
    )
    manifest = load_manifest(mp)
    only_large = build_local_queue_remainder_items(
        backup, manifest, min_bytes=32, include_guaranteed=True
    )
    assert {i["key"] for i in only_large} == {"K-DATA-2:big.iso"}
    skipped_g = build_local_queue_remainder_items(
        backup, manifest, min_bytes=32, include_guaranteed=False
    )
    assert skipped_g == []
    from_keys = build_local_queue_remainder_items_from_keys(
        backup,
        manifest,
        ["K-DATA-2:big.iso", "K-DATA-2:small.bin"],
        min_bytes=32,
        include_guaranteed=True,
    )
    assert {i["key"] for i in from_keys} == {"K-DATA-2:big.iso"}


def test_run_local_queue_remainder_records_failure_skip_bird(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    mp = state / "manifest.jsonl"
    bpath = backup / "K-DATA-2" / "iso.bin"
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"01234567")
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:iso.bin",
            "volume": "K-DATA-2",
            "rel": "iso.bin",
            "size": 8,
            "sha256": "f" * 64,
            "stage": "copied",
        },
    )
    summary = run_yandex_mirror_local_queue_remainder(
        state, backup, dest_root=yandex
    )
    assert summary["copied"] == 1
    ent = _entry("K-DATA-2", "iso.bin", 8)
    assert skip_backup_copy_after_upload_failure(state, ent, backup, load_manifest(mp))
    assert "K-DATA-2:iso.bin" in upload_failure_keys(state)


def test_run_local_queue_remainder_mirrors_and_drops_backup(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    mp = state / "manifest.jsonl"
    bpath = backup / "K-DATA-2" / "tail.bin"
    bpath.parent.mkdir(parents=True, exist_ok=True)
    bpath.write_bytes(b"01234567")
    append_manifest(
        mp,
        {
            "key": "K-DATA-2:tail.bin",
            "volume": "K-DATA-2",
            "rel": "tail.bin",
            "size": 8,
            "sha256": "c" * 64,
            "stage": "copied",
        },
    )
    summary = run_yandex_mirror_local_queue_remainder(
        state, backup, dest_root=yandex
    )
    assert summary["copied"] == 1
    assert summary["failed"] == 0
    assert has_yandex_anchor("K-DATA-2", "tail.bin", 8, dest_root=yandex)
    assert not bpath.exists()
    ypath = yandex / "K-DATA-2" / "tail.bin"
    assert ypath.read_bytes() == b"01234567"


def test_destination_summary_splits_icloud_and_yandex(layout):
    state = layout["state"]
    yandex = layout["yandex"]
    plan = 1_000_000
    entry = _entry("K-DATA-2", "big.bin", 400_000)
    record_upload_failure(state, entry, "upload timeout")
    dest = yandex / "K-DATA-2" / "small.bin"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"z" * 100_000)
    record_storage_location(
        state,
        key="K-DATA-2:small.bin",
        store="yandex",
        path=str(dest),
        size=100_000,
        note="test",
    )
    summary = build_destination_summary(
        state_dir=state,
        bytes_total=plan,
        dataless_bytes=200_000,
    )
    assert summary["yandex"]["anchored_bytes"] == 100_000
    assert summary["yandex"]["pending_bytes"] == 400_000
    assert summary["yandex"]["total_bytes"] == 500_000
    assert summary["icloud"]["target_bytes"] == plan - 500_000
    assert summary["icloud"]["done_bytes"] == 200_000
    assert summary["icloud"]["remain_bytes"] == summary["icloud"]["target_bytes"] - 200_000


def test_destination_summary_drops_guaranteed_from_yandex_pending(layout):
    state = layout["state"]
    plan = 1_000_000
    entry = _entry("K-DATA-2", "big.bin", 400_000)
    record_upload_failure(state, entry, "upload timeout")
    append_manifest(
        state / "manifest.jsonl",
        {
            "key": "K-DATA-2:big.bin",
            "volume": "K-DATA-2",
            "rel": "big.bin",
            "size": 400_000,
            "sha256": "abc",
            "stage": "guaranteed",
        },
    )
    summary = build_destination_summary(
        state_dir=state,
        bytes_total=plan,
        dataless_bytes=400_000,
    )
    assert summary["yandex"]["pending_files"] == 0
    assert summary["yandex"]["pending_bytes"] == 0
    assert summary["yandex"]["total_bytes"] == 0
    assert summary["icloud"]["target_bytes"] == plan
    assert summary["icloud"]["done_bytes"] == 400_000


def test_yandex_only_anchor_counts_as_ssd_copy(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "win.vdi"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 50)
    record_storage_location(
        state,
        key="K-DATA-2:win.vdi",
        store="yandex",
        path=str(dest),
        size=50,
        note="isz=0",
    )
    credit = yandex_only_anchor_totals(state, backup)
    assert credit == {"files": 1, "bytes": 50}
    progress = apply_yandex_ssd_credit(
        {
            "files_done": 10,
            "files_total": 11,
            "bytes_done": 100,
            "bytes_total": 150,
        },
        state_dir=state,
        backup_root=backup,
    )
    assert progress["files_done"] == 11
    assert progress["bytes_done"] == 150


def test_yandex_anchor_still_in_backup_not_double_counted(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    payload = b"x" * 50
    dest = yandex / "K-DATA-2" / "both.bin"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(payload)
    held = backup / "K-DATA-2" / "both.bin"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_bytes(payload)
    record_storage_location(
        state,
        key="K-DATA-2:both.bin",
        store="yandex",
        path=str(dest),
        size=50,
        note="also in BACKUP",
    )
    credit = yandex_only_anchor_totals(state, backup)
    assert credit == {"files": 0, "bytes": 0}
    progress = apply_yandex_ssd_credit(
        {
            "files_done": 1,
            "files_total": 1,
            "bytes_done": 50,
            "bytes_total": 50,
        },
        state_dir=state,
        backup_root=backup,
    )
    assert progress["files_done"] == 1
    assert progress["bytes_done"] == 50


def test_yandex_storage_counts_after_local_evict(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "gone.vdi"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 50)
    record_storage_location(
        state,
        key="K-DATA-2:gone.vdi",
        store="yandex",
        path=str(dest),
        size=50,
        note="evicted later",
    )
    dest.unlink()
    credit = yandex_only_anchor_totals(state, backup)
    assert credit == {"files": 1, "bytes": 50}


def test_yandex_ssd_credit_skips_empty_plan(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "win.vdi"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 50)
    record_storage_location(
        state,
        key="K-DATA-2:win.vdi",
        store="yandex",
        path=str(dest),
        size=50,
        note="isz=0",
    )
    empty = {
        "files_done": 0,
        "files_total": 0,
        "bytes_done": 0,
        "bytes_total": 0,
    }
    progress = apply_yandex_ssd_credit(
        empty, state_dir=state, backup_root=backup
    )
    assert progress == empty


def test_manifest_copy_credit_fills_restart_hole(layout):
    state = layout["state"]
    man = state / "manifest.jsonl"
    append_manifest(
        man,
        {
            "key": "K-DATA:a.bin",
            "volume": "K-DATA",
            "rel": "a.bin",
            "size": 10,
            "stage": "guaranteed",
        },
    )
    append_manifest(
        man,
        {
            "key": "K-DATA:b.bin",
            "volume": "K-DATA",
            "rel": "b.bin",
            "size": 20,
            "stage": "guaranteed",
        },
    )
    append_manifest(
        man,
        {
            "key": "K-DATA:c.bin",
            "volume": "K-DATA",
            "rel": "c.bin",
            "size": 5,
            "stage": "copied",
        },
    )
    import icloud_offload_work as work

    work._manifest_copy_credit_cache = None
    keys = {"K-DATA:a.bin", "K-DATA:b.bin", "K-DATA:c.bin"}
    progress = apply_manifest_copy_credit(
        {
            "files_done": 1,
            "files_total": 3,
            "bytes_done": 10,
            "bytes_total": 35,
        },
        state_dir=state,
        inventory_keys=keys,
    )
    assert progress["files_done"] == 2
    assert progress["bytes_done"] == 30


def test_manifest_copy_credit_keeps_higher_live_count(layout):
    state = layout["state"]
    append_manifest(
        state / "manifest.jsonl",
        {
            "key": "K-DATA:a.bin",
            "volume": "K-DATA",
            "rel": "a.bin",
            "size": 10,
            "stage": "guaranteed",
        },
    )
    import icloud_offload_work as work

    work._manifest_copy_credit_cache = None
    progress = apply_manifest_copy_credit(
        {
            "files_done": 2,
            "files_total": 2,
            "bytes_done": 30,
            "bytes_total": 30,
        },
        state_dir=state,
        inventory_keys={"K-DATA:a.bin", "K-DATA:b.bin"},
    )
    assert progress["files_done"] == 2
    assert progress["bytes_done"] == 30


def test_plan_copy_credit_does_not_double_count_yandex(layout):
    state = layout["state"]
    backup = layout["backup"]
    yandex = layout["yandex"]
    dest = yandex / "K-DATA-2" / "win.vdi"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"x" * 50)
    record_storage_location(
        state,
        key="K-DATA-2:win.vdi",
        store="yandex",
        path=str(dest),
        size=50,
        note="isz=0",
    )
    append_manifest(
        state / "manifest.jsonl",
        {
            "key": "K-DATA-2:win.vdi",
            "volume": "K-DATA-2",
            "rel": "win.vdi",
            "size": 50,
            "stage": "guaranteed",
        },
    )
    import icloud_offload_work as work

    work._manifest_copy_credit_cache = None
    progress = apply_plan_copy_credit(
        {
            "files_done": 0,
            "files_total": 1,
            "bytes_done": 0,
            "bytes_total": 50,
        },
        state_dir=state,
        backup_root=backup,
        inventory_keys={"K-DATA-2:win.vdi"},
    )
    assert progress["files_done"] == 1
    assert progress["bytes_done"] == 50