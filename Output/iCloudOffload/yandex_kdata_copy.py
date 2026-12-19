#!/usr/bin/env python3
"""Устарело: используйте scripts/icloud_yandex_mirror.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_yandex_mirror import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())