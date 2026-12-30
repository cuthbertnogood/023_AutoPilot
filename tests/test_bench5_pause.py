"""Bench5 harvest pause rules and copy accounting helpers."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from bench5_work import DATA_RESERVE_GIB, mb_s, pause_reason


def test_pause_buffer_cap() -> None:
    reserve = int(DATA_RESERVE_GIB * 1024**3)
    cap = 4 * 1024**3
    assert pause_reason(cap, cap, reserve * 2, reserve) == "buffer_cap"
    assert pause_reason(cap - 1, cap, reserve * 2, reserve) is None


def test_pause_data_reserve() -> None:
    reserve = int(DATA_RESERVE_GIB * 1024**3)
    assert pause_reason(0, None, reserve - 1, reserve) == "data_reserve"
    assert pause_reason(0, None, reserve, reserve) is None


def test_mb_s() -> None:
    assert mb_s(114 * 1024 * 1024, 1.0) == 114.0
    assert mb_s(100, 0) == 0.0
