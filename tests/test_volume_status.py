"""Volume cards must not stay green on a dead USB mount point."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import volume_mount_status  # noqa: E402


def test_ghost_mount_is_not_mounted(monkeypatch) -> None:
    monkeypatch.setattr(
        "icloud_offload_work.volume_is_available", lambda _path: False
    )
    monkeypatch.setattr(
        "icloud_offload_work.volume_is_readonly", lambda _path: True
    )
    st = volume_mount_status()
    assert st["K-DATA"]["mounted"] is False
    assert st["K-DATA-2"]["mounted"] is False
    assert st["K-DATA"]["read_only"] is None
