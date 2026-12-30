"""Duo segment encode and publication concat."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from autopilot.constants import ENCODER_DEFAULT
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
    cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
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
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr[-2000:] or str(exc)) from exc
    tmp.replace(out_path)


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