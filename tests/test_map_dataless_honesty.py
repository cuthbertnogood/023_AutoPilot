"""Map colour vs dataless; manifest promote settled → guaranteed."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    append_manifest,
    classify_stage,
    load_manifest,
    map_file_observation,
    promote_settled_copied,
)


def test_map_honours_dataless_when_manifest_copied(tmp_path: Path) -> None:
    f = tmp_path / "K-DATA" / "a.bin"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x")
    present = {"K-DATA:a.bin": f}
    row = {"stage": "copied", "sha256": "deadbeef"}

    with patch(
        "icloud_offload_work.dest_observation",
        return_value=(True, True, False),
    ):
        obs = map_file_observation(row, "K-DATA:a.bin", present, set())
        code = classify_stage(
            row, exists=obs[0], dataless=obs[1], partial=obs[2]
        )
    assert obs[1] is True
    assert code == "g"


def test_promote_settled_copied_raises_guaranteed(tmp_path: Path) -> None:
    backup = tmp_path / "backup"
    dest = backup / "K-DATA" / "a.bin"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"x")
    state = tmp_path / "state"
    state.mkdir()
    mp = state / "manifest.jsonl"
    key = "K-DATA:a.bin"
    append_manifest(
        mp,
        {
            "key": key,
            "volume": "K-DATA",
            "rel": "a.bin",
            "size": 1,
            "sha256": "c" * 64,
            "stage": "copied",
        },
    )
    manifest = load_manifest(mp)
    with patch("icloud_offload_work.upload_settled", return_value=True):
        n = promote_settled_copied(backup, mp, manifest)
    assert n == 1
    assert manifest[key]["stage"] == "guaranteed"