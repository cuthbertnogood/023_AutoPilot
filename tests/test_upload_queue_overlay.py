"""Live BACKUP walk wins over plan remain=0 and a stale Drive snapshot."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_status import (  # noqa: E402
    overlay_icloud_link_queue,
    overlay_live_backup_queue,
    prefer_fresh_icloud_link,
)


def test_overlay_hides_plan_done_when_walk_has_bytes() -> None:
    fc = overlay_live_backup_queue(
        {
            "local_queue": {"files": 448, "bytes": 0},
            "upload": {"remain_bytes": 0, "bps": None, "eta_s": 0.0},
            "wall": {"eta_s": 0.0},
        },
        queue_files=448,
        queue_bytes=64_345_139,
        upload_rate={"bps": 25_408_926.0},
    )
    assert fc["local_queue"] == {"files": 448, "bytes": 64_345_139}
    assert fc["upload"]["remain_bytes"] == 64_345_139
    assert fc["upload"]["eta_s"] == round(64_345_139 / 25_408_926.0, 1)
    assert fc["upload"]["eta_s"] > 2
    assert fc["wall"]["eta_s"] == fc["upload"]["eta_s"]


def test_overlay_keeps_larger_plan_remain() -> None:
    fc = overlay_live_backup_queue(
        {"upload": {"remain_bytes": 8_000_000_000, "eta_s": 400.0}},
        queue_files=10,
        queue_bytes=50_000_000,
        upload_rate={"bps": 20_000_000.0},
    )
    assert fc["upload"]["remain_bytes"] == 8_000_000_000
    assert fc["upload"]["eta_s"] == round(8_000_000_000 / 20_000_000.0, 1)


def test_overlay_empty_queue_is_done() -> None:
    fc = overlay_live_backup_queue(
        {"upload": {"remain_bytes": 0, "eta_s": 0.0}, "wall": {"eta_s": 0.0}},
        queue_files=0,
        queue_bytes=0,
        upload_rate={"bps": 10.0},
    )
    assert fc["local_queue"] == {"files": 0, "bytes": 0}
    assert fc["upload"]["remain_bytes"] == 0
    assert fc["upload"]["eta_s"] == 0.0


def test_overlay_no_bps_drops_false_zero_eta() -> None:
    fc = overlay_live_backup_queue(
        {"upload": {"remain_bytes": 0, "eta_s": 0.0}, "wall": {"eta_s": 0.0}},
        queue_files=12,
        queue_bytes=1_000_000,
        upload_rate={"bps": None},
    )
    assert fc["upload"]["remain_bytes"] == 1_000_000
    assert fc["upload"]["eta_s"] is None
    assert fc["wall"]["eta_s"] is None


def test_link_file_newer_than_memory() -> None:
    memory = {
        "ok": True,
        "checked_at": "2026-12-20T01:23:26.143115+00:00",
        "queue_bytes": 15_431_936_957,
        "queue_files": 464,
    }
    loaded = {
        "ok": True,
        "checked_at": "2026-12-20T01:58:04.124076+00:00",
        "queue_bytes": 47_832_115,
        "queue_files": 446,
    }
    out = prefer_fresh_icloud_link(memory, loaded)
    assert out["queue_bytes"] == 47_832_115
    assert out["queue_files"] == 446


def test_link_memory_used_when_file_older() -> None:
    memory = {
        "ok": True,
        "checked_at": "2026-12-20T02:00:00+00:00",
        "queue_bytes": 1,
    }
    loaded = {
        "ok": True,
        "checked_at": "2026-12-20T01:00:00+00:00",
        "queue_bytes": 99,
    }
    assert prefer_fresh_icloud_link(memory, loaded)["queue_bytes"] == 1


def test_link_file_used_when_memory_empty() -> None:
    memory = {"ok": None, "detail": ""}
    loaded = {"ok": True, "checked_at": "2026-12-20T01:00:00+00:00", "queue_bytes": 5}
    assert prefer_fresh_icloud_link(memory, loaded)["queue_bytes"] == 5


def test_overlay_icloud_link_queue_keeps_quota() -> None:
    out = overlay_icloud_link_queue(
        {
            "ok": True,
            "detail": "свободно 1.55 TB",
            "queue_files": 448,
            "queue_bytes": 64_345_139,
            "logical_bytes": 1,
        },
        queue_files=42,
        queue_bytes=596_128,
    )
    assert out["queue_files"] == 42
    assert out["queue_bytes"] == 596_128
    assert out["ok"] is True
    assert out["logical_bytes"] == 1


def test_bird_upload_view_ignores_stale_worker(monkeypatch, tmp_path) -> None:
    from icloud_offload_work import bird_upload_view

    stale = tmp_path / "upload_status.json"
    stale.write_text(
        '{"progress": {"queue_files": 448, "queue_bytes": 64345139}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "icloud_offload_work.DEFAULT_STATE_DIR", tmp_path, raising=False
    )
    monkeypatch.setattr(
        "icloud_offload_work.backup_local_queue_snapshot",
        lambda root=None, force=False: {"files": 42, "bytes": 596128},
    )
    monkeypatch.setattr(
        "icloud_offload_work.icloud_link_snapshot",
        lambda: {"checked_at": "2026-12-20T02:00:00+00:00"},
    )
    monkeypatch.setattr("icloud_offload_work.note_queue_bytes", lambda _n: None)
    monkeypatch.setattr(
        "icloud_offload_work.queue_upload_rate",
        lambda _n: {"bps": None, "eta_s": None, "idle_s": 0},
    )
    view = bird_upload_view(probe_busy=False)
    assert view["queue_files"] == 42
    assert view["queue_bytes"] == 596128
