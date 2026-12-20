from pathlib import Path

from scripts.icloud_offload_work import (
    FileEntry,
    dest_for,
    dest_matches_entry,
    locate_dest,
)


def test_locate_dest_truncated_basename(tmp_path: Path) -> None:
    vol = "K-DATA"
    size = 12345
    long_name = "RE " + ("x" * 200) + ".msg"
    rel = f"Ultimatec/a/{long_name}"
    short = Path(long_name).name[:139]  # emulate APFS truncation
    parent = tmp_path / vol / "Ultimatec" / "a"
    parent.mkdir(parents=True)
    (parent / short).write_bytes(b"z" * size)

    entry = FileEntry(volume=vol, rel=rel, src=tmp_path / "ssd" / rel, size=size)
    canonical = dest_for(entry, tmp_path)
    assert not canonical.exists()
    located = locate_dest(entry, tmp_path)
    assert located.name == short
    assert dest_matches_entry(located, entry)