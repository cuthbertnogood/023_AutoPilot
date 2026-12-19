"""APFS lone-surrogate names must not crash JSON status / inventory."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    FileEntry,
    append_manifest,
    load_manifest,
    write_inventory,
    read_inventory,
)
from json_utf8 import dumps, utf8_bytes, utf8_text  # noqa: E402

REL = "work_no_sync/" + "x" * 70 + "\udcd0\udc9d.rar"


def test_dumps_surrogate_rel_is_valid_utf8() -> None:
    raw = dumps({"rel": REL}, ensure_ascii=False)
    raw.encode("utf-8")
    assert json.loads(raw)["rel"] == REL


def test_status_log_line_that_used_to_crash() -> None:
    line = f"01:49:33 skip unverified dest: {REL}"
    raw = dumps({"log": [line]}, ensure_ascii=False, indent=2)
    raw.encode("utf-8")
    assert REL.encode("utf-8", "backslashreplace").decode() in utf8_text(line)


def test_utf8_text_keeps_cyrillic() -> None:
    assert utf8_text("норникель") == "норникель"
    assert "\\udcd0" in utf8_text("a\udcd0b")


def test_utf8_bytes_roundtrip() -> None:
    assert utf8_bytes(REL).decode("utf-8", "surrogatepass") == REL


def test_inventory_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "inventory.jsonl"
    entry = FileEntry(
        volume="K-DATA",
        rel=REL,
        src=Path("/Volumes/K-DATA") / REL,
        size=90588,
    )
    write_inventory(path, [entry])
    path.read_text(encoding="utf-8")
    rows = read_inventory(path)
    assert rows[0][0] == "K-DATA"
    assert rows[0][1] == REL
    assert rows[0][2] == 90588


def test_manifest_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "manifest.jsonl"
    append_manifest(
        path,
        {"key": f"K-DATA:{REL}", "volume": "K-DATA", "rel": REL, "size": 1},
    )
    path.read_text(encoding="utf-8")
    loaded = load_manifest(path)
    assert loaded[f"K-DATA:{REL}"]["rel"] == REL
