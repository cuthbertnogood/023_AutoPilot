#!/usr/bin/env python3
"""Fast step-1: join contiguous 1-min 70mai Normal clips into one MP4 (stream copy).

Does NOT re-encode. Does NOT dual-stack Front/Back (that's step 2).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent

CLIP_RE = re.compile(
    r"^(?P<mode>NO|EV|PA|LA)"
    r"(?P<date>\d{8})-(?P<time>\d{6})-"
    r"(?P<seq>\d+)(?P<cam>[FB])\.MP4$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Clip:
    path: Path
    seq: int
    start_key: str  # YYYYMMDDHHMMSS from filename


def parse_clip(path: Path) -> Clip | None:
    m = CLIP_RE.match(path.name)
    if not m:
        return None
    return Clip(
        path=path,
        seq=int(m.group("seq")),
        start_key=m.group("date") + m.group("time"),
    )


def list_clips(folder: Path) -> list[Clip]:
    clips = []
    for p in folder.iterdir():
        if not p.is_file():
            continue
        c = parse_clip(p)
        if c:
            clips.append(c)
    clips.sort(key=lambda c: (c.seq, c.start_key, c.path.name))
    return clips


def contiguous_runs(clips: list[Clip]) -> list[list[Clip]]:
    """Split where sequence number jumps (engine off / Event stole a seq)."""
    if not clips:
        return []
    runs: list[list[Clip]] = [[clips[0]]]
    for c in clips[1:]:
        if c.seq == runs[-1][-1].seq + 1:
            runs[-1].append(c)
        else:
            runs.append([c])
    return runs


def write_concat_list(clips: list[Clip], list_path: Path) -> None:
    # ffmpeg concat demuxer: one absolute path per line, escaped for single quotes
    lines = []
    for c in clips:
        escaped = str(c.path.resolve()).replace("'", r"'\''")
        lines.append(f"file '{escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ffmpeg_concat_copy(list_path: Path, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    print(" ".join(cmd), file=sys.stderr)
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--mount",
        default="/Volumes/NO NAME",
        help="SD card mount root",
    )
    ap.add_argument(
        "--camera",
        choices=("Front", "Back"),
        default="Front",
        help="Which Normal folder to stitch",
    )
    ap.add_argument(
        "--run",
        type=int,
        default=-1,
        help="0-based contiguous run index; default = longest run",
    )
    ap.add_argument(
        "--list-only",
        action="store_true",
        help="Only print runs, do not write video",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output MP4 path (default: …/AutoPilot/trips/normal_<cam>_runN.mp4 under the media root from paths.json)",
    )
    args = ap.parse_args()

    folder = Path(args.mount) / "Normal" / args.camera
    if not folder.is_dir():
        print(f"missing folder: {folder}", file=sys.stderr)
        return 1

    clips = list_clips(folder)
    runs = contiguous_runs(clips)
    if not runs:
        print("no clips found", file=sys.stderr)
        return 1

    print(f"{folder}: {len(clips)} clips → {len(runs)} runs", file=sys.stderr)
    for i, run in enumerate(runs):
        a, b = run[0], run[-1]
        print(
            f"  [{i}] seq {a.seq}-{b.seq}  "
            f"{len(run)} clips (~{len(run)} min)  "
            f"{a.path.name} … {b.path.name}",
            file=sys.stderr,
        )

    if args.list_only:
        return 0

    idx = args.run if args.run >= 0 else max(range(len(runs)), key=lambda i: len(runs[i]))
    if idx < 0 or idx >= len(runs):
        print(f"--run {idx} out of range 0..{len(runs)-1}", file=sys.stderr)
        return 1

    run = runs[idx]
    if args.out is None:
        if str(_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS))
        from bench_work import media_root  # noqa: WPS433

        trips_dir = media_root() / "trips"
        trips_dir.mkdir(parents=True, exist_ok=True)
        out = trips_dir / f"normal_{args.camera.lower()}_run{idx}.mp4"
    else:
        out = args.out

    with tempfile.NamedTemporaryFile("w", suffix=".ffconcat", delete=False) as tf:
        list_path = Path(tf.name)
    try:
        write_concat_list(run, list_path)
        ffmpeg_concat_copy(list_path, out)
    finally:
        list_path.unlink(missing_ok=True)

    print(f"wrote {out} ({len(run)} clips, stream copy)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
