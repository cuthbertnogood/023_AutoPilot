#!/usr/bin/env python3
"""One-shot snapshot for iCloud offload observation (API + disk + sockets)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from happ_vpn import vpn_status_line  # noqa: E402
DEFAULT_APPEND = ROOT / "docs/icloud-offload-repair-observations.jsonl"


def _socks() -> int:
    n = 0
    for name in ("bird", "cloudd", "nsurlsessiond"):
        pids = subprocess.run(
            ["pgrep", "-x", name], capture_output=True, text=True
        ).stdout.split()
        for pid in pids:
            out = subprocess.run(
                [
                    "lsof",
                    "-nP",
                    "-a",
                    "-p",
                    pid,
                    "-iTCP",
                    "-sTCP:ESTABLISHED",
                ],
                capture_output=True,
                text=True,
            ).stdout
            n += sum(
                1
                for ln in out.splitlines()
                if "->" in ln and "127.0.0.1" not in ln
            )
    return n


def _api(path: str) -> dict:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8792{path}", timeout=5) as r:
            return json.loads(r.read().decode())
    except OSError as exc:
        return {"error": str(exc)}


def snapshot() -> dict:
    status_path = ROOT / "Output/iCloudOffload/status.json"
    status = {}
    if status_path.is_file():
        status = json.loads(status_path.read_text(encoding="utf-8"))
    vpn_line = vpn_status_line()
    iface = "?"
    for ln in subprocess.run(
        ["route", "-n", "get", "default"], capture_output=True, text=True
    ).stdout.splitlines():
        if "interface:" in ln:
            iface = ln.split(":", 1)[1].strip()
    return {
        "ts": datetime.now().astimezone().isoformat(timespec="minutes"),
        "source": "icloud_offload_observe_snapshot",
        "ssd": {v: Path(f"/Volumes/{v}").is_dir() for v in ("K-DATA", "K-DATA-2")},
        "vpn": vpn_line,
        "default_if": iface,
        "upload_sockets": _socks(),
        "main": {
            "phase": status.get("phase"),
            "message": status.get("message"),
            "current_file": status.get("current_file"),
        },
        "api_status": _api("/api/status"),
        "upload_status": _api("/api/upload/status"),
        "failures": (_api("/api/upload/failures") or {}).get("files"),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--append",
        nargs="?",
        const=str(DEFAULT_APPEND),
        default="",
        metavar="PATH",
        help="append JSON line to journal (default: docs/icloud-offload-repair-observations.jsonl)",
    )
    args = p.parse_args()
    row = snapshot()
    line = json.dumps(row, ensure_ascii=False)
    print(line)
    if args.append:
        path = Path(args.append)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


if __name__ == "__main__":
    main()