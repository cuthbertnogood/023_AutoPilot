"""Map classifies iCloud-truncated basenames via locate_dest."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from scripts.icloud_offload_work import (
    append_manifest,
    build_file_map_payload,
)


def _write_state(state: Path, volume: str, rel: str, size: int) -> None:
    state.mkdir(parents=True)
    (state / "inventory.jsonl").write_text(
        json.dumps(
            {"volume": volume, "rel": rel, "size": size},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    append_manifest(
        state / "manifest.jsonl",
        {
            "key": f"{volume}:{rel}",
            "volume": volume,
            "rel": rel,
            "size": size,
            "sha256": "a" * 64,
            "stage": "copied",
        },
    )


def _codes(payload: dict) -> dict[str, int]:
    return {k: int((payload["counts"][k] or {}).get("files") or 0) for k in payload["counts"]}


def test_map_truncated_basename_is_copied_not_disk(tmp_path: Path) -> None:
    state = tmp_path / "state"
    backup = tmp_path / "backup"
    vol = "K-DATA"
    size = 12345
    long_name = "RE " + ("x" * 200) + ".msg"
    rel = f"Ultimatec/a/{long_name}"
    short = Path(long_name).stem[:40] + ".msg"
    parent = backup / vol / "Ultimatec" / "a"
    parent.mkdir(parents=True)
    (parent / short).write_bytes(b"z" * size)
    _write_state(state, vol, rel, size)

    payload = build_file_map_payload(state_dir=state, backup_root=backup)
    counts = _codes(payload)
    assert counts["d"] == 0
    assert counts["x"] == 0
    assert counts["c"] == 1
    block = payload["groups"][0]["blocks"][0]
    assert block[2] == "c"
    assert short in str(block[-1])


def test_map_truncated_dataless_is_guaranteed(tmp_path: Path) -> None:
    state = tmp_path / "state"
    backup = tmp_path / "backup"
    vol = "K-DATA"
    size = 8
    long_name = "RE " + ("я" * 90) + ".msg"
    rel = f"Ultimatec/a/{long_name}"
    short = Path(long_name).stem[:20] + ".msg"
    parent = backup / vol / "Ultimatec" / "a"
    parent.mkdir(parents=True)
    dest = parent / short
    dest.write_bytes(b"z" * size)
    _write_state(state, vol, rel, size)

    with patch(
        "scripts.icloud_offload_work.dest_observation",
        return_value=(True, True, False),
    ):
        payload = build_file_map_payload(state_dir=state, backup_root=backup)
    counts = _codes(payload)
    assert counts["d"] == 0
    assert counts["x"] == 0
    assert counts["g"] == 1
