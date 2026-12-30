"""Duo segment encode and publication concat."""

from __future__ import annotations

import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from autopilot.constants import ENCODER_DEFAULT
from autopilot.status_snapshot import (
    parse_ffmpeg_progress_field,
    parse_ffmpeg_progress_out_time_ms,
)
from autopilot.io_util import ffprobe_duration, ffprobe_nb_frames, run_checked
from autopilot.planner import EncodeSegment, PassManifest
from autopilot.timeline import Slot, mode_fps

DUO_SCALE = (
    "scale=1920:1080:force_original_aspect_ratio=decrease,"
    "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}"
)


def _round_frames(duration_s: float, fps: int) -> int:
    return max(1, int(round(duration_s * fps)))


def build_segment_filter(
    slots: list[Slot],
    *,
    fps: int,
    input_index: dict[Path, int],
) -> tuple[str, str, list[str]]:
    """Return filter_complex, video_out label, audio concat pieces."""
    parts: list[str] = []
    stack_labels: list[str] = []
    audio_labels: list[str] = []
    for i, slot in enumerate(slots):
        dur = slot.duration_s
        frames = _round_frames(dur, fps)
        fd = f"{dur:.6f}"
        f_lbl = f"vf{i}"
        b_lbl = f"vb{i}"
        s_lbl = f"vs{i}"
        if slot.front:
            idx = input_index[slot.front.path]
            parts.append(
                f"[{idx}:v]{DUO_SCALE.format(fps=fps)},trim=duration={fd},setpts=PTS-STARTPTS[{f_lbl}]"
            )
            parts.append(
                f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=duration={fd},asetpts=PTS-STARTPTS[af{i}]"
            )
            audio_labels.append(f"[af{i}]")
        else:
            parts.append(
                f"color=c=black:s=1920x1080:r={fps}:d={fd},format=yuv420p,trim=duration={fd},"
                f"setpts=PTS-STARTPTS[{f_lbl}]"
            )
            parts.append(
                f"anullsrc=r=48000:cl=stereo:d={fd},atrim=duration={fd},asetpts=PTS-STARTPTS[af{i}]"
            )
            audio_labels.append(f"[af{i}]")
        if slot.back:
            idx = input_index[slot.back.path]
            parts.append(
                f"[{idx}:v]{DUO_SCALE.format(fps=fps)},trim=duration={fd},setpts=PTS-STARTPTS[{b_lbl}]"
            )
        else:
            parts.append(
                f"color=c=black:s=1920x1080:r={fps}:d={fd},format=yuv420p,trim=duration={fd},"
                f"setpts=PTS-STARTPTS[{b_lbl}]"
            )
        parts.append(f"[{f_lbl}][{b_lbl}]vstack=inputs=2[{s_lbl}]")
        stack_labels.append(f"[{s_lbl}]")
    n = len(stack_labels)
    parts.append("".join(stack_labels) + f"concat=n={n}:v=1:a=0[vout]")
    parts.append("".join(audio_labels) + f"concat=n={n}:v=0:a=1[aout]")
    return ";".join(parts), "[vout]", ["[aout]"]


def encode_segment(
    slots: list[Slot],
    out_path: Path,
    *,
    fps: int,
    bitrate: str,
    encoder: str = ENCODER_DEFAULT,
    on_progress: Callable[[int, float], None] | None = None,
    metrics: dict[str, float | int | str | None] | None = None,
    ffmpeg_loglevel: str = "error",
    input_source: str | None = None,
) -> None:
    paths: list[Path] = []
    for slot in slots:
        if slot.front and slot.front.path not in paths:
            paths.append(slot.front.path)
        if slot.back and slot.back.path not in paths:
            paths.append(slot.back.path)
    input_index = {p: i for i, p in enumerate(paths)}
    filt, vout, _ = build_segment_filter(slots, fps=fps, input_index=input_index)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".part.mp4")
    duration_s = sum(s.duration_s for s in slots)
    cmd: list[str] = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        ffmpeg_loglevel,
        "-y",
        "-progress",
        "pipe:1",
        "-nostats",
    ]
    for p in paths:
        cmd.extend(["-i", str(p)])
    cmd.extend(
        [
            "-filter_complex",
            filt,
            "-map",
            vout,
            "-map",
            "[aout]",
            "-c:v",
            encoder,
            "-b:v",
            bitrate,
            "-allow_sw",
            "0",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(tmp),
        ]
    )
    wall0 = time.perf_counter()
    prog = _run_ffmpeg(
        cmd,
        duration_s=duration_s,
        on_progress=on_progress,
        metrics=metrics,
    )
    tmp.replace(out_path)
    if metrics is not None:
        wall = time.perf_counter() - wall0
        metrics["wall_s"] = round(wall, 3)
        metrics["duration_s"] = round(duration_s, 3)
        metrics["realtime_factor"] = round(duration_s / wall, 3) if wall > 0 else None
        metrics["input_count"] = len(paths)
        metrics["output_bytes"] = out_path.stat().st_size if out_path.is_file() else 0
        if input_source:
            metrics["input_source"] = input_source
        metrics["write_path"] = str(out_path.parent)
        if prog:
            metrics.update(prog)


def _run_ffmpeg(
    cmd: list[str],
    *,
    duration_s: float,
    on_progress: Callable[[int, float], None] | None,
    metrics: dict[str, float | int | str | None] | None = None,
) -> dict[str, float | int | str | None]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    t0 = time.perf_counter()
    last_cb = 0.0
    out_time_ms = 0
    progress_tail: dict[str, str] = {}
    for line in proc.stdout:
        ms = parse_ffmpeg_progress_out_time_ms(line)
        if ms is not None:
            out_time_ms = ms
        field = parse_ffmpeg_progress_field(line)
        if field:
            progress_tail[field[0]] = field[1]
        if line.strip() == "progress=end":
            break
        elapsed = time.perf_counter() - t0
        if on_progress and duration_s > 0 and elapsed - last_cb >= 0.5:
            pct = min(99, int(out_time_ms / 1_000_000 / duration_s * 100))
            on_progress(pct, elapsed)
            last_cb = elapsed
    stderr = proc.stderr.read() if proc.stderr else ""
    code = proc.wait()
    if code != 0:
        raise RuntimeError((stderr or "")[-2000:] or f"ffmpeg exit {code}")
    if on_progress:
        on_progress(100, time.perf_counter() - t0)
    out: dict[str, float | int | str | None] = {}
    if progress_tail:
        if progress_tail.get("speed"):
            out["speed"] = progress_tail["speed"]
        if progress_tail.get("fps"):
            try:
                out["fps"] = float(progress_tail["fps"])
            except ValueError:
                out["fps"] = progress_tail["fps"]
        for key in ("dup_frames", "drop_frames"):
            if progress_tail.get(key):
                try:
                    out[key] = int(progress_tail[key])
                except ValueError:
                    out[key] = progress_tail[key]
        if progress_tail.get("bitrate"):
            out["bitrate_progress"] = progress_tail["bitrate"]
    if stderr and metrics is not None:
        out["stderr_chars"] = len(stderr)
        if len(stderr) <= 12000:
            out["stderr"] = stderr
        else:
            out["stderr"] = stderr[-12000:]
    if metrics is not None and out:
        metrics.update(out)
    return out


def verify_segment(segment: EncodeSegment, path: Path, fps: int) -> None:
    dur = ffprobe_duration(path)
    if abs(dur - segment.duration_s) > 2.0:
        raise RuntimeError(f"Segment {segment.id} duration {dur:.2f} != {segment.duration_s:.2f}")
    frames = ffprobe_nb_frames(path)
    expected = segment.frame_count or _round_frames(segment.duration_s, fps)
    if frames and abs(frames - expected) > 2:
        raise RuntimeError(f"Segment {segment.id} frames {frames} != {expected}")


def concat_publication(segment_paths: list[Path], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        for p in segment_paths:
            esc = str(p).replace("'", "'\\''")
            tf.write(f"file '{esc}'\n")
        list_path = Path(tf.name)
    try:
        run_checked(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_path),
                "-c",
                "copy",
                str(out_path),
            ]
        )
    finally:
        list_path.unlink(missing_ok=True)


def verify_publication(
    manifest: PassManifest, mode: str, pub_index: int, out_path: Path
) -> None:
    pub = next(
        p for p in manifest.publications if p.mode == mode and p.index == pub_index
    )
    dur = ffprobe_duration(out_path)
    from autopilot.constants import DURATION_TOLERANCE_SEC

    if abs(dur - pub.duration_s) > DURATION_TOLERANCE_SEC:
        raise RuntimeError(
            f"Publication {pub_index} duration {dur:.3f} != manifest {pub.duration_s:.3f}"
        )


def slots_for_segment(
    all_slots: list[Slot],
    segment: EncodeSegment,
) -> list[Slot]:
    return [s for s in all_slots if segment.slot_start <= s.index <= segment.slot_end]