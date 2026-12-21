from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    FileEntry,
    ScanSummary,
    _scan_files_on_volume,
    _scan_packages_on_volume,
    apply_scan_plan_totals_to_progress,
    copy_package_and_verify,
    dest_matches_entry,
    scan_plan_totals,
    sha256_tree,
)


def _scan_tree(root: Path) -> ScanSummary:
    summary = ScanSummary()
    vol_stats = {"files": 0, "bytes": 0, "missing": 0}
    _scan_packages_on_volume(
        "VOL",
        root,
        summary,
        vol_stats,
        on_tick=None,
        tick_every_files=10_000,
        tick_every_sec=999.0,
        mount_check=None,
        stop=None,
        last_tick=0.0,
    )
    _scan_files_on_volume(
        "VOL",
        root,
        summary,
        vol_stats,
        on_tick=None,
        tick_every_files=10_000,
        tick_every_sec=999.0,
        mount_check=None,
        stop=None,
        last_tick=0.0,
    )
    summary.volumes["VOL"] = vol_stats
    return summary


def test_scan_collapses_app_bundles(tmp_path: Path) -> None:
    pkg = tmp_path / "Tool.app" / "Contents" / "MacOS"
    pkg.mkdir(parents=True)
    (pkg / "bin").write_bytes(b"ab" * 50)
    (tmp_path / "readme.txt").write_text("hi")

    summary = _scan_tree(tmp_path)
    by_rel = {e.rel: e for e in summary.files}
    assert set(by_rel) == {"Tool.app", "readme.txt"}
    assert by_rel["Tool.app"].package is True
    assert by_rel["readme.txt"].package is False
    assert by_rel["Tool.app"].size == 100


def test_copy_package_roundtrip(tmp_path: Path) -> None:
    src_pkg = tmp_path / "src" / "Bundle.app" / "Contents"
    src_pkg.mkdir(parents=True)
    (src_pkg / "data").write_bytes(b"z" * 20)
    dest = tmp_path / "dest" / "Bundle.app"
    entry = FileEntry(
        volume="V",
        rel="Bundle.app",
        src=src_pkg.parent,
        size=20,
        package=True,
    )
    digest, nbytes = copy_package_and_verify(
        entry,
        dest,
        pause_check=lambda: False,
        stop_check=lambda: False,
    )
    assert nbytes == 20
    assert dest.is_dir()
    assert dest_matches_entry(dest, entry)
    assert sha256_tree(dest) == digest


def test_scan_plan_totals_dedupes_inventory_keys() -> None:
    rows = [
        FileEntry("K", "a.bin", Path("/x"), 100),
        FileEntry("K", "a.bin", Path("/x"), 100),
        FileEntry("K", "b.bin", Path("/x"), 5),
    ]
    files, bytes_total = scan_plan_totals(rows)
    assert files == 2
    assert bytes_total == 105
    progress = apply_scan_plan_totals_to_progress(
        {"files_done": 99, "bytes_done": 999, "files_total": 3, "bytes_total": 205},
        rows,
    )
    assert progress["files_total"] == 2
    assert progress["files_done"] == 2
    assert progress["bytes_total"] == 105
    assert progress["bytes_done"] == 105