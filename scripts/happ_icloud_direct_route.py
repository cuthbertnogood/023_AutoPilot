#!/usr/bin/env python3
"""Apple / iCloud / Yandex Disk bypass for Happ VPN.

1. Roscom routing merge (``~/bin/happ-merge-ru-route.py --happ``) into plist.
2. Optional kernel routes via ``happ_icloud_os_bypass.sh`` (needs sudoers once).

Happ (non-Plus) often ignores plist routing until the profile is applied; kernel
routes are the reliable fix for system apps (bird, Yandex.Disk) while VPN stays on.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
APPS = {
    "happ": HOME
    / "Library/Group Containers/group.su.ffg.happ/Library/Preferences/group.su.ffg.happ.plist",
    "plus": HOME
    / "Library/Group Containers/group.su.ffg.happ.plus/Library/Preferences/group.su.ffg.happ.plus.plist",
}
MERGE = HOME / "bin/happ-merge-ru-route.py"
PROFILE_TAG = "roscom-whitelist-icloud"


def vpn_plist(which: str) -> Path:
    if which == "auto":
        for name, path in (("Happ", APPS["happ"]), ("Happ Plus", APPS["plus"])):
            out = subprocess.run(
                ["scutil", "--nc", "status", name],
                capture_output=True,
                text=True,
            )
            if (out.stdout or "").splitlines()[:1] and out.stdout.splitlines()[0].startswith(
                "Connected"
            ):
                return path
        return APPS["happ"]
    return APPS[which]


def merge_flag(which: str) -> str:
    return "--plus" if which == "plus" else "--happ"


def routing_merged(plist_path: Path) -> bool:
    raw = plistlib.loads(plist_path.read_bytes()).get("connectedConfigJson")
    if not raw:
        return False
    blob = json.dumps(json.loads(raw).get("routing", {}))
    return "geosite:APPLE" in blob and "icloud.com" in blob


SOCKS_DIRECT = "socks5h://127.0.0.1:10820"


def run_merge(which: str, *, restart_tunnel: bool) -> int:
    if not MERGE.is_file():
        print(f"Missing {MERGE}", file=sys.stderr)
        return 1
    cmd = [sys.executable, str(MERGE), merge_flag(which)]
    if restart_tunnel:
        cmd.append("--restart-tunnel")
    return subprocess.run(cmd, check=False).returncode


def os_bypass() -> bool:
    script = Path(__file__).resolve().parent / "happ_icloud_os_bypass.sh"
    return subprocess.run([str(script)], check=False).returncode == 0


def access_log(which: str) -> Path:
    key = "happ" if which != "plus" else "plus"
    base = APPS[key].parent.parent / "Application Support/Xray/logs/access.log"
    return base


PROBE_HOSTS = (
    ("gateway.icloud.com", "icloud"),
    ("disk.yandex.ru", "yandex"),
)


def os_route_direct(host: str) -> tuple[bool, str]:
    out = subprocess.run(
        ["route", "-n", "get", host],
        capture_output=True,
        text=True,
        check=False,
    )
    body = out.stdout or ""
    if "interface: en0" in body and "gateway:" in body:
        return True, f"{host} via en0 (kernel bypass)"
    return False, (body.strip() or "route get failed")[:200]


def probe(which: str) -> tuple[bool, str]:
    lines: list[str] = []
    all_ok = True
    for host, label in PROBE_HOSTS:
        ok_os, detail = os_route_direct(host)
        lines.append(f"{label}: {detail}")
        all_ok = all_ok and ok_os
    os_detail = "; ".join(lines)
    icloud_ok, _ = os_route_direct(PROBE_HOSTS[0][0])
    if all_ok:
        return True, os_detail
    if icloud_ok:
        return False, os_detail

    log = access_log(which)
    if not log.is_file():
        return False, os_detail
    before = log.read_text(encoding="utf-8", errors="replace").count("\n")
    subprocess.run(
        [
            "curl",
            "-sS",
            "--max-time",
            "10",
            "-x",
            SOCKS_DIRECT,
            "-o",
            "/dev/null",
            "https://gateway.icloud.com/",
        ],
        check=False,
    )
    time.sleep(0.4)
    for line in reversed(log.read_text(encoding="utf-8", errors="replace").splitlines()[before:]):
        if "gateway.icloud.com" in line:
            ok = "-> direct" in line or ">> direct" in line
            return ok, line
    return False, f"{os_detail}; no gateway.icloud.com in access.log (socks-direct)"


def apply(which: str, *, os_routes: bool, reload_tunnel: bool) -> int:
    plist = vpn_plist(which)
    rc = run_merge(which, restart_tunnel=reload_tunnel)
    if rc not in (0, 2) and not routing_merged(plist):
        return rc
    if os_routes and not os_bypass():
        print("OS routes failed (run: sudo ./scripts/install_happ_icloud_sudoers.sh)", file=sys.stderr)
    return 0


def ensure_os_bypass(*, retries: int = 36, delay: float = 5.0) -> None:
    """After login/reboot Wi‑Fi gateway may be missing for a while."""
    for attempt in range(retries):
        if os_bypass():
            print(f"os_bypass ok (attempt {attempt + 1})", flush=True)
            return
        print(f"os_bypass retry {attempt + 1}/{retries}", flush=True)
        time.sleep(delay)
    print("os_bypass: gave up (no Wi‑Fi gateway?)", flush=True)


def daemon(which: str, interval: float) -> None:
    print(f"daemon {which} every {interval}s", flush=True)
    ensure_os_bypass()
    while True:
        plist = vpn_plist(which)
        if plist.is_file() and plistlib.loads(plist.read_bytes()).get("connectedConfigJson"):
            if not routing_merged(plist):
                run_merge(which, restart_tunnel=False)
        os_bypass()
        time.sleep(interval)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--app", choices=("auto", "happ", "plus"), default="auto")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--apply-os-routes", action="store_true")
    p.add_argument("--reload-tunnel", action="store_true")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--daemon", action="store_true")
    p.add_argument("--wait", type=float, default=0.0)
    args = p.parse_args()
    if args.wait:
        time.sleep(args.wait)

    which = args.app
    if args.daemon:
        daemon(which, 12.0)
        return 0

    code = 0
    if args.apply:
        code = apply(which, os_routes=args.apply_os_routes, reload_tunnel=args.reload_tunnel)
    elif args.apply_os_routes:
        code = 0 if os_bypass() else 5
    elif args.reload_tunnel:
        code = run_merge(which, restart_tunnel=True)
    else:
        code = run_merge(which, restart_tunnel=False)

    if args.probe:
        ok, detail = probe(which)
        print(detail)
        if not ok and code == 0:
            code = 3
    return code


if __name__ == "__main__":
    raise SystemExit(main())