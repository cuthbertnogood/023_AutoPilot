"""SSD forecast ETA uses credited remain_bytes, not raw transfer_rate eta."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import build_forecast, copy_eta_seconds  # noqa: E402


def test_copy_eta_seconds_prefers_remain_over_stale_meter() -> None:
    remain = 30_359_071
    bps = 361_797.8
    assert copy_eta_seconds(remain, {"bps": bps, "eta_s": 79_126.8}) == round(
        remain / bps, 1
    )


def test_build_forecast_ssd_eta_matches_credited_remain() -> None:
    remain = 30_359_071
    bps = 361_797.8
    total = 229_667_642_593
    fc = build_forecast(
        bytes_total=total,
        bytes_done=total - remain,
        dataless_bytes=201_040_951_861,
        partial_progress=0,
        queue_files=10,
        copy_rate={"bps": bps, "eta_s": 79_126.8, "elapsed_s": 75.3},
        upload_rate={"bps": 2088.6, "eta_s": 8174.2},
        yandex_reserved_bytes=28_626_690_732,
    )
    assert fc["ssd"]["remain_bytes"] == remain
    assert fc["ssd"]["eta_s"] == round(remain / bps, 1)
    assert fc["ssd"]["eta_s"] < 200