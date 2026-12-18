#!/usr/bin/env python3
"""Happ VPN: read status and start (скрипты проекта VPN не отключают)."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

HAPP_VPN_NAME = "Happ"


def _scutil_nc(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["scutil", "--nc", *args],
        capture_output=True,
        text=True,
    )


def vpn_status_line() -> str:
    out = _scutil_nc("status", HAPP_VPN_NAME)
    lines = (out.stdout or "").splitlines()
    return lines[0].strip() if lines else "?"


def vpn_connected() -> bool:
    first = vpn_status_line().lower()
    return first.startswith("connected")


def _vpn_wait_connected(*, timeout_s: float) -> bool:
    deadline = time.monotonic() + max(1.0, timeout_s)
    while time.monotonic() < deadline:
        if vpn_connected():
            return True
        time.sleep(1.0)
    return vpn_connected()


def vpn_start(*, timeout_s: float = 45.0) -> bool:
    if vpn_connected():
        return True
    _scutil_nc("start", HAPP_VPN_NAME)
    return _vpn_wait_connected(timeout_s=timeout_s)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="первая строка scutil --nc status")
    sub.add_parser("start", help="запустить Happ, если не Connected")

    args = p.parse_args()
    if args.cmd == "status":
        print(vpn_status_line())
        return 0
    if args.cmd == "start":
        ok = vpn_start()
        print(f"{HAPP_VPN_NAME}: {'connected' if ok else 'start failed'}")
        return 0 if ok else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())