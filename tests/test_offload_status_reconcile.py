"""Publish-time reconcile: phase/message vs volume cards and thread hints."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_status import ThreadHints, reconcile_offload_snapshot  # noqa: E402

_BOTH_MOUNTED = {
    "K-DATA": {"mounted": True, "read_only": True},
    "K-DATA-2": {"mounted": True, "read_only": True},
}


def test_waiting_ssd_unchanged_when_volumes_missing() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "waiting_ssd",
            "message": "жду подключения: K-DATA, K-DATA-2",
            "volumes": {
                "K-DATA": {"mounted": False},
                "K-DATA-2": {"mounted": False},
            },
        },
        hints=ThreadHints(),
    )
    assert out["phase"] == "waiting_ssd"
    assert "status_reconciled" not in out


def test_waiting_ssd_with_scan_thread_becomes_scanning() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "waiting_ssd",
            "message": "подключите Kingston XS2000 (тома K-DATA и K-DATA-2)",
            "volumes": _BOTH_MOUNTED,
            "scan": {},
        },
        hints=ThreadHints(scan_alive=True),
    )
    assert out["phase"] == "scanning"
    assert out["phase_raw"] == "waiting_ssd"
    assert "подключите" not in out["message"].lower()


def test_waiting_ssd_mounted_wait_thread_preparing() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "waiting_ssd",
            "message": "подключите Kingston XS2000",
            "volumes": _BOTH_MOUNTED,
        },
        hints=ThreadHints(wait_ssd_alive=True),
    )
    assert out["phase"] == "scanning"
    assert "read-only" in out["message"].lower() or "подготовка" in out["message"].lower()


def test_waiting_ssd_mounted_ready_idle() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "waiting_ssd",
            "message": "подключите Kingston XS2000",
            "volumes": _BOTH_MOUNTED,
            "ready_for_copy": True,
        },
        hints=ThreadHints(),
    )
    assert out["phase"] == "idle"
    assert "готово" in out["message"].lower()


def test_stale_error_unmount_softens() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "error",
            "message": "не осталось смонтированных томов",
            "volumes": _BOTH_MOUNTED,
            "paused": False,
        },
        hints=ThreadHints(),
    )
    assert out["phase"] == "idle"
    assert "смонтированы" in out["message"]


def test_stale_error_readonly_softens() -> None:
    out = reconcile_offload_snapshot(
        {
            "phase": "error",
            "message": "не удалось перевести тома в read-only",
            "volumes": _BOTH_MOUNTED,
            "paused": True,
        },
        hints=ThreadHints(),
    )
    assert out["phase"] == "paused"
    assert "устарела" in out["message"]