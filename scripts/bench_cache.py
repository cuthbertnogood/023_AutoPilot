#!/usr/bin/env python3
"""Inventory bench work files and drop them from macOS page cache (F_NOCACHE).

Keeps staged sources untouched unless explicitly requested. Typical use: after
ffmpeg finishes, evict the huge out/*.mp4 so mp4_merge can keep staged clips hot.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from bench_work import default_work_dir  # noqa: E402

F_NOCACHE = 48  # macOS fcntl


def _file_row(path: Path, *, kind: str) -> dict[str, Any]:
    st = path.stat()
    return {
        "path": str(path),
        "name": path.name,
        "kind": kind,
        "bytes": st.st_size,
        "mtime": st.st_mtime,
    }


def inventory(work_dir: Path | None = None) -> dict[str, Any]:
    work = (work_dir or default_work_dir()).expanduser().resolve()
    staged_dir = work / "staged"
    out_dir = work / "out"
    staged: list[dict[str, Any]] = []
    outs: list[dict[str, Any]] = []
    if staged_dir.is_dir():
        for p in sorted(staged_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in {".mp4", ".mov"}:
                staged.append(_file_row(p, kind="staged"))
    if out_dir.is_dir():
        for p in sorted(out_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".partial"}:
                outs.append(_file_row(p, kind="out"))
    staged_bytes = sum(x["bytes"] for x in staged)
    out_bytes = sum(x["bytes"] for x in outs)
    return {
        "work_dir": str(work),
        "staged": staged,
        "out": outs,
        "staged_count": len(staged),
        "out_count": len(outs),
        "staged_bytes": staged_bytes,
        "out_bytes": out_bytes,
        "hint": (
            "Исходники (staged) лучше оставить в кэше. "
            "Имеет смысл вытеснять out/*.mp4 (особенно ffmpeg_*) перед mp4_merge."
        ),
    }


def evict_path(path: Path) -> dict[str, Any]:
    """Advise kernel not to keep path in UBC; sequential read with F_NOCACHE."""
    path = path.expanduser().resolve()
    if not path.is_file():
        return {"path": str(path), "ok": False, "error": "missing"}
    size = path.stat().st_size
    try:
        import fcntl

        fd = os.open(str(path), os.O_RDONLY)
        try:
            fcntl.fcntl(fd, F_NOCACHE, 1)
            # Touch pages with nocache so dirty/resident copy can be reclaimed.
            chunk = 8 * 1024 * 1024
            while True:
                buf = os.read(fd, chunk)
                if not buf:
                    break
        finally:
            os.close(fd)
        return {"path": str(path), "ok": True, "bytes": size}
    except OSError as exc:
        return {"path": str(path), "ok": False, "error": str(exc), "bytes": size}


def evict_outs(
    work_dir: Path | None = None,
    *,
    names: list[str] | None = None,
    ffmpeg_only: bool = False,
) -> dict[str, Any]:
    inv = inventory(work_dir)
    targets = list(inv["out"])
    if ffmpeg_only:
        targets = [r for r in targets if r["name"].startswith("ffmpeg_")]
    if names:
        want = set(names)
        targets = [r for r in targets if r["name"] in want or r["path"] in want]
    results = [evict_path(Path(r["path"])) for r in targets]
    ok_n = sum(1 for r in results if r.get("ok"))
    freed = sum(int(r.get("bytes") or 0) for r in results if r.get("ok"))
    return {
        "ok": ok_n == len(results),
        "evicted": ok_n,
        "failed": len(results) - ok_n,
        "bytes": freed,
        "results": results,
        "work_dir": inv["work_dir"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-dir", type=Path, default=None)
    ap.add_argument("--inventory", action="store_true")
    ap.add_argument("--evict-out", action="store_true", help="F_NOCACHE all out/*")
    ap.add_argument(
        "--evict-ffmpeg",
        action="store_true",
        help="F_NOCACHE only out/ffmpeg_*",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    work = args.work_dir

    if args.evict_ffmpeg:
        data = evict_outs(work, ffmpeg_only=True)
    elif args.evict_out:
        data = evict_outs(work)
    else:
        data = inventory(work)
        args.inventory = True

    text = json.dumps(data, indent=2, ensure_ascii=False)
    print(text)
    return 0 if data.get("ok", True) is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
