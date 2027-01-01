#!/usr/bin/env python3
"""Hypothesis bench: smear vs ffmpeg on concat -c copy (step 1 of AutoPilot).

Tests whether smear can accelerate the most common operation:
contiguous Normal clips → one trip MP4 via stream copy.

Stages clips to local disk first (fair race), then runs both tools.
Records wall time, throughput, and whether smear used native path or fell back to FFmpeg.

Requires:
  - ffmpeg / ffprobe on PATH
  - smear on PATH (or --smear path)
  - SMEAR_SAY=1 is set automatically so we can see routing

Usage:
  python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1 --limit 10
  python3 scripts/bench_smear_vs_ffmpeg.py --camera Front --run 1          # full run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from concat_normal_run import contiguous_runs, list_clips, write_concat_list  # noqa: E402


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def probe_duration(path: Path) -> float | None:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            text=True,
        ).strip()
        return float(out)
    except Exception:
        return None


def mb_s(nbytes: int, seconds: float) -> float | None:
    if seconds <= 0:
        return None
    return (nbytes / 1_000_000) / seconds


def stage_clips(clips: list, stage_dir: Path, force: bool = False) -> tuple[list[Path], float, int]:
    stage_dir.mkdir(parents=True, exist_ok=True)
    if force:
        for p in stage_dir.iterdir():
            if p.is_file():
                p.unlink()
    staged: list[Path] = []
    total = 0
    t0 = time.perf_counter()
    for i, clip in enumerate(clips, 1):
        dest = stage_dir / clip.path.name
        if not force and dest.is_file() and dest.stat().st_size == clip.path.stat().st_size:
            staged.append(dest)
            total += dest.stat().st_size
            print(f"  reuse {i}/{len(clips)} {dest.name}", file=sys.stderr)
        else:
            partial = dest.with_suffix(dest.suffix + ".partial")
            shutil.copyfile(clip.path, partial)
            partial.replace(dest)
            staged.append(dest)
            total += dest.stat().st_size
            print(f"  stage {i}/{len(clips)} {dest.name}", file=sys.stderr)
    return staged, time.perf_counter() - t0, total


def run_tool(
    tool: str,
    staged: list[Path],
    out: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run concat -c copy with the given tool. Returns timing + routing info."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)

    with tempfile.NamedTemporaryFile("w", suffix=".ffconcat", delete=False) as tf:
        list_path = Path(tf.name)

    class _C:
        def __init__(self, p: Path) -> None:
            self.path = p

    write_concat_list([_C(p) for p in staged], list_path)

    cmd = [
        tool,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_path),
        "-c", "copy",
        "-movflags", "+faststart",
        str(out),
    ]

    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - t0

    list_path.unlink(missing_ok=True)

    result: dict[str, Any] = {
        "tool": tool,
        "seconds": round(elapsed, 3),
        "returncode": proc.returncode,
        "out_bytes": out.stat().st_size if out.is_file() else 0,
        "stderr_tail": (proc.stderr or "")[-2000:],
    }

    # Detect smear routing from SMEAR_SAY=1 output
    stderr = proc.stderr or ""
    if "done by smear" in stderr.lower() or "smear" in stderr.lower() and "native" in stderr.lower():
        result["routing"] = "native"
    elif "ffmpeg does it" in stderr.lower() or "fallback" in stderr.lower():
        result["routing"] = "ffmpeg_fallback"
    else:
        result["routing"] = "unknown"

    if proc.returncode != 0:
        result["error"] = True

    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mount", default="/Volumes/NO NAME")
    ap.add_argument("--camera", choices=("Front", "Back"), default="Front")
    ap.add_argument("--run", type=int, default=1, help="1-based run index (longest first by default)")
    ap.add_argument("--limit", type=int, default=0, help="limit number of clips (0 = all)")
    ap.add_argument("--stage-dir", type=Path, default=None)
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--smear", default="smear", help="path to smear binary")
    ap.add_argument("--ffmpeg", default="ffmpeg", help="path to ffmpeg binary")
    ap.add_argument("--force-stage", action="store_true")
    args = ap.parse_args()

    mount = Path(args.mount)
    if not mount.is_dir():
        print(f"mount not found: {mount}", file=sys.stderr)
        return 1

    clips = list_clips(mount, args.camera)
    if not clips:
        print(f"no clips for {args.camera}", file=sys.stderr)
        return 1

    runs = contiguous_runs(clips)
    if not runs:
        print("no contiguous runs", file=sys.stderr)
        return 1

    # Longest first
    runs.sort(key=lambda r: len(r), reverse=True)
    if args.run < 1 or args.run > len(runs):
        print(f"run {args.run} out of range (1..{len(runs)})", file=sys.stderr)
        return 1

    selected = runs[args.run - 1]
    if args.limit and args.limit < len(selected):
        selected = selected[: args.limit]

    print(f"Selected run #{args.run}: {len(selected)} clips", file=sys.stderr)

    stamp = _now()
    work_root = args.out_dir or (ROOT / "Output" / "Bench" / f"smear_{stamp}")
    stage_dir = args.stage_dir or (work_root / "stage")
    out_dir = work_root / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("Staging clips...", file=sys.stderr)
    staged, stage_sec, total_bytes = stage_clips(selected, stage_dir, force=args.force_stage)
    print(f"Staged {len(staged)} clips, {total_bytes/1e9:.2f} GB in {stage_sec:.1f}s", file=sys.stderr)

    results: dict[str, Any] = {
        "stamp": stamp,
        "camera": args.camera,
        "run": args.run,
        "clips": len(staged),
        "bytes_total": total_bytes,
        "stage_seconds": round(stage_sec, 2),
        "tools": {},
    }

    # ffmpeg first (baseline)
    print("\n=== ffmpeg ===", file=sys.stderr)
    ff_out = out_dir / f"ffmpeg_{stamp}.mp4"
    ff_res = run_tool(args.ffmpeg, staged, ff_out)
    ff_res["MB_s"] = mb_s(ff_res["out_bytes"], ff_res["seconds"])
    ff_res["duration"] = probe_duration(ff_out)
    results["tools"]["ffmpeg"] = ff_res
    print(f"  {ff_res['seconds']:.2f}s  {ff_res.get('MB_s') or 0:.1f} MB/s", file=sys.stderr)

    # smear
    print("\n=== smear ===", file=sys.stderr)
    smear_out = out_dir / f"smear_{stamp}.mp4"
    smear_res = run_tool(
        args.smear,
        staged,
        smear_out,
        extra_env={"SMEAR_SAY": "1"},
    )
    smear_res["MB_s"] = mb_s(smear_res["out_bytes"], smear_res["seconds"])
    smear_res["duration"] = probe_duration(smear_out)
    results["tools"]["smear"] = smear_res
    print(
        f"  {smear_res['seconds']:.2f}s  {smear_res.get('MB_s') or 0:.1f} MB/s  routing={smear_res.get('routing')}",
        file=sys.stderr,
    )

    # ratio
    if ff_res["seconds"] > 0 and smear_res["seconds"] > 0 and not smear_res.get("error"):
        results["speedup"] = round(ff_res["seconds"] / smear_res["seconds"], 2)
    else:
        results["speedup"] = None

    results_path = work_root / "results.json"
    results_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"\nResults: {results_path}", file=sys.stderr)
    if results.get("speedup"):
        print(f"Speedup: {results['speedup']}×", file=sys.stderr)

    return 0 if not smear_res.get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
