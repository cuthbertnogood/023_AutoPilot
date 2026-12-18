#!/usr/bin/env python3
"""Apple / iCloud bypass for Happ VPN.

1. Roscom routing merge (``~/bin/happ-merge-ru-route.py --happ``) into plist.
2. Optional kernel /32 routes via ``happ_icloud_os_bypass.sh`` (needs sudoers once).

Happ (non-Plus) often ignores plist routing until the profile is applied; kernel
routes are the reliable fix while VPN stays on.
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
    return "geosite:APPLE" in blob and "0.0.0.0/0" in blob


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


def probe(which: str) -> tuple[bool, str]:
    log = access_log(which)
    if not log.is_file():
        return False, "access.log missing"
    before = log.read_text(encoding="utf-8", errors="replace").count("\n")
    subprocess.run(
        [
            "curl",
            "-sS",
            "--max-time",
            "10",
            "-x",
            "socks5h://127.0.0.1:10808",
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
    return False, "no gateway.icloud.com in access.log"


def apply(which: str, *, os_routes: bool, reload_tunnel: bool) -> int:
    plist = vpn_plist(which)
    rc = run_merge(which, restart_tunnel=reload_tunnel)
    if rc not in (0, 2) and not routing_merged(plist):
        return rc
    if os_routes and not os_bypass():
        print("OS routes failed (run: sudo ./scripts/install_happ_icloud_sudoers.sh)", file=sys.stderr)
    return 0


def daemon(which: str, interval: float) -> None:
    print(f"daemon {which} every {interval}s", flush=True)
    while True:
        plist = vpn_plist(which)
        if plist.is_file() and plistlib.loads(plist.read_bytes()).get("connectedConfigJson"):
            if not routing_merged(plist):
                run_merge(which, restart_tunnel=False)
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