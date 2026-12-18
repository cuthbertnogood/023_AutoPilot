#!/usr/bin/env python3
"""Держит веб-страницу выгрузки iCloud в этом терминале.

Ctrl+C, SIGTERM или закрытие терминала останавливает сервер и дочерние процессы.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "Output" / "iCloudOffload"
PORT = 8792


def main() -> int:
    sys.path.insert(0, str(ROOT / "scripts"))
    from icloud_offload import serve_foreground

    return serve_foreground(STATE, PORT, open_browser=True)


if __name__ == "__main__":
    raise SystemExit(main())