#!/usr/bin/env python3
"""Bench Duo stack encode: h264_videotoolbox vs hevc_videotoolbox (one Normal minute pair)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_BENCH_DIR = ROOT / "Output" / "Bench"
sys.path.insert(0, str(ROOT / "scripts"))

from bench_work import media_root  # noqa: E402
from concat_normal_run import list_clips  # noqa: E402

DEFAULT_MOUNT = Path("/Volumes/NO NAME")
VIDEO_BITRATE = "8M"
DUO_FILTER = (
    "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
    "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[v0];"
    "[1:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
    "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[v1];"
    "[v0][v1]vstack=inputs=2[v]"
)
ENCODERS: tuple[tuple[str, str], ...] = (
    ("h264_videotoolbox", "duo_h264.mp4"),
    ("hevc_videotoolbox", "duo_hevc.mp4"),
)


def find_paired_normal_clips(mount: Path) -> tuple[Path, Path]:
    front_dir = mount / "Normal" / "Front"
    back_dir = mount / "Normal" / "Back"
    if not front_dir.is_dir() or not back_dir.is_dir():
        print(f"Normal/Front or Normal/Back missing under {mount}", file=sys.stderr)
        raise SystemExit(1)
    by_seq_f = {c.seq: c.path for c in list_clips(front_dir)}
    for c in list_clips(back_dir):
        if c.seq in by_seq_f:
            return by_seq_f[c.seq], c.path
    print("no paired Normal clip (same seq) on card", file=sys.stderr)
    raise SystemExit(1)


def probe_duration_s(path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return float(out)


def run_duo_encode(front: Path, back: Path, encoder: str, out: Path) -> float:
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(front),
        "-i",
        str(back),
        "-filter_complex",
        DUO_FILTER,
        "-map",
        "[v]",
        "-map",
        "0:a?",
        "-c:v",
        encoder,
        "-b:v",
        VIDEO_BITRATE,
        "-allow_sw",
        "0",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(out),
    ]
    t0 = time.perf_counter()
    subprocess.run(cmd, check=True)
    return time.perf_counter() - t0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mount",
        type=Path,
        default=DEFAULT_MOUNT,
        help=f"SD mount (default: {DEFAULT_MOUNT})",
    )
    parser.add_argument("--front", type=Path, help="Front clip (overrides --mount pair lookup)")
    parser.add_argument("--back", type=Path, help="Back clip")
    args = parser.parse_args()

    if args.front and args.back:
        front, back = args.front, args.back
    elif args.front or args.back:
        print("pass both --front and --back, or neither", file=sys.stderr)
        return 1
    else:
        front, back = find_paired_normal_clips(args.mount)

    duration_s = probe_duration_s(front)
    work_out = media_root() / "bench" / "work" / "out"
    results: list[dict[str, object]] = []

    for encoder, out_name in ENCODERS:
        out_path = work_out / out_name
        elapsed_s = run_duo_encode(front, back, encoder, out_path)
        size_bytes = out_path.stat().st_size
        rt = duration_s / elapsed_s if elapsed_s > 0 else 0.0
        row = {
            "encoder": encoder,
            "out": str(out_path),
            "elapsed_s": round(elapsed_s, 3),
            "duration_s": round(duration_s, 3),
            "realtime_factor": round(rt, 3),
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "video_bitrate_target": VIDEO_BITRATE,
        }
        results.append(row)
        print(
            f"{encoder}: {elapsed_s:.2f}s  "
            f"realtime×{rt:.2f}  {row['size_mb']} MB  → {out_path}",
            file=sys.stderr,
        )

    payload = {
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "front": str(front),
        "back": str(back),
        "runs": results,
    }
    OUTPUT_BENCH_DIR.mkdir(parents=True, exist_ok=True)
    json_path = OUTPUT_BENCH_DIR / "duo_encoder.json"
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {json_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())