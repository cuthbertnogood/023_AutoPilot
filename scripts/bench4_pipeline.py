#!/usr/bin/env python3
"""Bench4: pipeline bottleneck diagnostics with internal cache staging."""

from __future__ import annotations

import argparse
import dataclasses
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from autopilot.encode import (  # noqa: E402
    concat_publication,
    encode_segment,
    slots_for_segment,
    verify_segment,
)
from autopilot.planner import (  # noqa: E402
    load_manifest,
    plan_pass,
    write_manifest,
)
from autopilot.registry import load_published_clip_names, pull_ff_only  # noqa: E402
from autopilot.timeline import (  # noqa: E402
    Slot,
    build_slots,
    list_mode_clips,
    mode_fps,
    pair_clips,
    probe_clips,
    split_normal_trips,
)
from autopilot.planner import _filter_slots  # noqa: E402
from autopilot_paths import autopilot_registry_clone, bench_cache_root, sd_card_mount  # noqa: E402
from bench4_work import (  # noqa: E402
    OUTPUT_BENCH4_DIR,
    append_run_log,
    bench4_cache_root,
    bench4_pass_dir,
    bench4_publish_on_media,
    bench4_staged_dir,
    bench4_work_dir,
    internal_disk_id,
    sd_disk_id,
    write_results,
    write_status,
)
from bench_host_stats import HostMonitor, write_phase_svg  # noqa: E402


def _log(msg: str) -> None:
    print(msg, flush=True)
    append_run_log(msg)


def clear_old_bench_caches() -> None:
    root = bench_cache_root()
    for name in ("bench", "bench2"):
        p = root / name
        if p.is_dir():
            _log(f"clear cache {p}")
            shutil.rmtree(p)


def _clip_paths_from_slots(slots: list[Slot]) -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for s in slots:
        for clip in (s.front, s.back):
            if clip and clip.path not in seen:
                seen.add(clip.path)
                out.append(clip.path)
    return out


def _remap_slots(slots: list[Slot], staged_dir: Path) -> list[Slot]:
    out: list[Slot] = []
    for s in slots:
        front = None
        back = None
        if s.front:
            front = dataclasses.replace(s.front, path=staged_dir / s.front.name)
        if s.back:
            back = dataclasses.replace(s.back, path=staged_dir / s.back.name)
        out.append(dataclasses.replace(s, front=front, back=back))
    return out


def stage_clips(paths: list[Path], dest: Path) -> dict[str, Any]:
    dest.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    total = 0
    files: list[dict[str, Any]] = []
    for i, src in enumerate(paths, 1):
        if not src.is_file():
            raise FileNotFoundError(src)
        size = src.stat().st_size
        dst = dest / src.name
        t1 = time.perf_counter()
        shutil.copy2(src, dst)
        dt = time.perf_counter() - t1
        total += size
        mbs = (size / (1024**2)) / dt if dt > 0 else 0
        files.append(
            {
                "name": src.name,
                "bytes": size,
                "copy_s": round(dt, 3),
                "mb_s": round(mbs, 2),
            }
        )
        write_status(
            {
                "phase": "stage",
                "stage": {"state": "running", "pct": int(i / len(paths) * 99), "file": src.name},
            }
        )
    wall = time.perf_counter() - t0
    summary = {
        "files": len(paths),
        "bytes": total,
        "wall_s": round(wall, 3),
        "mb_s": round((total / (1024**2)) / wall, 2) if wall > 0 else 0,
        "per_file": files,
    }
    _log(f"stage done {summary['files']} files {summary['mb_s']} MB/s")
    return summary


def sequential_read_mb_s(path: Path, *, label: str) -> dict[str, Any]:
    size = path.stat().st_size
    chunk = 8 * 1024 * 1024
    t0 = time.perf_counter()
    read = 0
    with path.open("rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            read += len(block)
    wall = time.perf_counter() - t0
    return {
        "probe": "sequential_read",
        "label": label,
        "path": str(path),
        "bytes": read,
        "wall_s": round(wall, 3),
        "mb_s": round((read / (1024**2)) / wall, 2) if wall > 0 else 0,
    }


def ffmpeg_null_run(args: list[str], *, probe: str, label: str, duration_hint: float = 0) -> dict[str, Any]:
    t0 = time.perf_counter()
    subprocess.run(args, check=True, capture_output=True)
    wall = time.perf_counter() - t0
    out: dict[str, Any] = {
        "probe": probe,
        "label": label,
        "wall_s": round(wall, 3),
    }
    if duration_hint > 0:
        out["duration_s"] = duration_hint
        out["realtime_factor"] = round(duration_hint / wall, 3) if wall > 0 else None
    return out


def run_probes(
    sample_front: Path,
    sample_back: Path,
    staged_front: Path,
    staged_back: Path,
    fps: int,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    results.append(sequential_read_mb_s(sample_front, label="sd_front"))
    results.append(sequential_read_mb_s(staged_front, label="cache_front"))
    dur_f = _probe_duration(sample_front)
    results.append(
        ffmpeg_null_run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(sample_front), "-f", "null", "-"],
            probe="decode_front",
            label="sd_front_hevc",
            duration_hint=dur_f,
        )
    )
    results.append(
        ffmpeg_null_run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(staged_front),
                "-f",
                "null",
                "-",
            ],
            probe="decode_front",
            label="cache_front_hevc",
            duration_hint=dur_f,
        )
    )
    scale_filter = (
        "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25[v0];"
        "[1:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25[v1];"
        "[v0][v1]vstack=inputs=2[v]"
    )
    results.append(
        ffmpeg_null_run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(sample_front),
                "-i",
                str(sample_back),
                "-filter_complex",
                scale_filter,
                "-map",
                "[v]",
                "-f",
                "null",
                "-",
            ],
            probe="scale_vstack",
            label="sd_pair",
            duration_hint=min(dur_f, _probe_duration(sample_back)),
        )
    )
    minute = min(60.0, dur_f)
    duo_filter = (
        "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps="
        f"{fps}[v0];"
        "[1:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps="
        f"{fps}[v1];"
        "[v0][v1]vstack=inputs=2[v]"
    )
    for label, f, b in (
        ("minute_duo_sd", sample_front, sample_back),
        ("minute_duo_cache", staged_front, staged_back),
    ):
        out = bench4_work_dir() / "probes" / f"{label}.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(f),
                "-i",
                str(b),
                "-filter_complex",
                duo_filter,
                "-map",
                "[v]",
                "-map",
                "0:a?",
                "-c:v",
                "h264_videotoolbox",
                "-b:v",
                "8M",
                "-allow_sw",
                "0",
                "-t",
                str(minute),
                str(out),
            ],
            check=True,
        )
        wall = time.perf_counter() - t0
        results.append(
            {
                "probe": "minute_duo_encode",
                "label": label,
                "wall_s": round(wall, 3),
                "duration_s": minute,
                "realtime_factor": round(minute / wall, 3) if wall > 0 else None,
                "out": str(out),
            }
        )
    return results


def _probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    ).strip()
    return float(out)


def encode_segment_logged(
    slots: list[Slot],
    seg,
    out_path: Path,
    *,
    fps: int,
    bitrate: str,
    input_source: str,
    status_doc: dict[str, Any],
) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    write_status(
        {
            **status_doc,
            "phase": "encode",
            "encode": {
                "segment_id": seg.id,
                "input_source": input_source,
                "state": "running",
                "pct": 0,
            },
        }
    )

    def on_progress(pct: int, elapsed: float) -> None:
        write_status(
            {
                **status_doc,
                "phase": "encode",
                "encode": {
                    "segment_id": seg.id,
                    "input_source": input_source,
                    "state": "running",
                    "pct": pct,
                    "elapsed_s": round(elapsed, 1),
                    "realtime_factor": metrics.get("realtime_factor"),
                },
            }
        )

    encode_segment(
        slots,
        out_path,
        fps=fps,
        bitrate=bitrate,
        metrics=metrics,
        ffmpeg_loglevel="info",
        input_source=input_source,
        on_progress=on_progress,
    )
    verify_segment(seg, out_path, fps)
    metrics["segment_id"] = seg.id
    _log(
        f"encode {seg.id} {input_source} rt={metrics.get('realtime_factor')} "
        f"speed={metrics.get('speed')} in={metrics.get('input_count')}"
    )
    log_seg = out_path.parent / f"{seg.id}.{input_source}.metrics.json"
    log_seg.write_text(
        __import__("json").dumps(metrics, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return metrics


def run_bench(*, clear_cache: bool = True, finalize: bool = True) -> int:
    mount = Path(sd_card_mount())
    if not mount.is_dir():
        _log("SD card not mounted")
        return 1
    OUTPUT_BENCH4_DIR.mkdir(parents=True, exist_ok=True)
    if clear_cache:
        clear_old_bench_caches()
    bench4_cache_root().mkdir(parents=True, exist_ok=True)
    bench4_work_dir().mkdir(parents=True, exist_ok=True)

    repo = autopilot_registry_clone()
    pull_ff_only(repo)
    published = load_published_clip_names(repo)
    manifest = plan_pass(
        mount,
        published,
        pass_id="bench4",
        profile="fast",
        privacy="private",
        modes=("Normal",),
        max_trips=1,
    )
    if not manifest.publications:
        _log("No unpublished Normal clips to plan")
        return 1
    pub = manifest.publications[0]
    pass_dir = bench4_pass_dir()
    (pass_dir / "segments").mkdir(parents=True, exist_ok=True)
    write_manifest(manifest, pass_dir)
    fps = mode_fps(pub.mode)

    from autopilot.runner import _mask_published_clips

    clips = list_mode_clips(mount, "Normal")
    probe_clips(clips)
    pairs = pair_clips(clips)
    slots_all = build_slots(pairs, mode="Normal")
    split_normal_trips(slots_all)
    slots_all = _filter_slots(slots_all, published)
    slots_all = _mask_published_clips(slots_all, published)
    trip_idxs = {seg.trip_index for seg in pub.segments}
    slots_sd = [s for s in slots_all if s.trip_index in trip_idxs]
    if not slots_sd:
        _log(f"No slots for trips {sorted(trip_idxs)}")
        return 1
    trip_idx = pub.segments[0].trip_index
    clip_paths = _clip_paths_from_slots(slots_sd)

    status_base = {
        "pass_id": "bench4",
        "trip_index": trip_idx,
        "duration_s": pub.duration_s,
        "segments": len(pub.segments),
        "cache_root": str(bench4_cache_root()),
        "sd_mount": str(mount),
    }
    write_status({**status_base, "phase": "init"})

    sd_disk = sd_disk_id()
    int_disk = internal_disk_id()
    monitor = HostMonitor(
        watch_path=bench4_cache_root(),
        disk=sd_disk,
        disk_secondary=int_disk,
    )
    monitor.start()

    stage_stats = stage_clips(clip_paths, bench4_staged_dir())
    slots_cache = _remap_slots(slots_sd, bench4_staged_dir())
    sample = slots_sd[0]
    assert sample.front and sample.back
    staged0 = slots_cache[0]
    assert staged0.front and staged0.back
    probes = run_probes(
        sample.front.path,
        sample.back.path,
        staged0.front.path,
        staged0.back.path,
        fps,
    )

    seg0 = pub.segments[0]
    slots_seg0_sd = slots_for_segment(slots_sd, seg0)
    slots_seg0_cache = slots_for_segment(slots_cache, seg0)
    baseline_dir = bench4_work_dir() / "baseline_sd"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    baseline_metrics = encode_segment_logged(
        slots_seg0_sd,
        seg0,
        baseline_dir / f"{seg0.id}.mp4",
        fps=fps,
        bitrate=manifest.bitrate,
        input_source="sd",
        status_doc=status_base,
    )
    probe_metrics = encode_segment_logged(
        slots_seg0_cache,
        seg0,
        bench4_work_dir() / "baseline_cache" / f"{seg0.id}.mp4",
        fps=fps,
        bitrate=manifest.bitrate,
        input_source="cache",
        status_doc=status_base,
    )
    probes.append({"probe": "segment_ab", "label": "seg0_sd", **baseline_metrics})
    probes.append({"probe": "segment_ab", "label": "seg0_cache", **probe_metrics})

    segment_metrics: list[dict[str, Any]] = []
    for seg in pub.segments:
        slots = slots_for_segment(slots_cache, seg)
        out = pass_dir / "segments" / Path(seg.path).name
        seg.status = "running"
        m = encode_segment_logged(
            slots,
            seg,
            out,
            fps=fps,
            bitrate=manifest.bitrate,
            input_source="cache",
            status_doc=status_base,
        )
        seg.status = "done"
        segment_metrics.append(m)

    duo_path = pass_dir / pub.output_rel
    t0 = time.perf_counter()
    seg_paths = [pass_dir / "segments" / Path(s.path).name for s in pub.segments]
    concat_publication(seg_paths, duo_path)
    concat_s = time.perf_counter() - t0
    concat_stats = {
        "wall_s": round(concat_s, 3),
        "bytes": duo_path.stat().st_size if duo_path.is_file() else 0,
    }
    _log(f"concat done in {concat_s:.1f}s size={concat_stats['bytes']}")

    host_stats = monitor.stop()
    write_phase_svg(
        "bench4_encode",
        host_stats.get("series") or [],
        OUTPUT_BENCH4_DIR / "host_encode_latest.svg",
    )

    rt_vals = [float(m["realtime_factor"]) for m in segment_metrics if m.get("realtime_factor")]
    avg_rt = sum(rt_vals) / len(rt_vals) if rt_vals else 0
    bottleneck = _guess_bottleneck(
        stage_stats,
        probes,
        segment_metrics,
        baseline_metrics,
        probe_metrics,
    )

    results = {
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pass_id": "bench4",
        "trip_index": trip_idx,
        "duration_s": pub.duration_s,
        "stage": stage_stats,
        "probes": probes,
        "segments": segment_metrics,
        "concat": concat_stats,
        "avg_realtime_factor": round(avg_rt, 3),
        "host_stats": host_stats,
        "bottleneck": bottleneck,
        "refs": {"bench3_rt": 1.63, "minute_bench_rt": 3.9},
    }
    write_results(results)
    write_status({**status_base, "phase": "done", "bottleneck": bottleneck, "avg_rt": avg_rt})

    _write_latest_md(results, bottleneck)
    if finalize:
        _finalize(results, duo_path)
    return 0


def _guess_bottleneck(
    stage: dict[str, Any],
    probes: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    baseline_sd: dict[str, Any],
    baseline_cache: dict[str, Any],
) -> str:
    read_sd = next((p for p in probes if p.get("probe") == "sequential_read" and p.get("label") == "sd_front"), {})
    read_cache = next(
        (p for p in probes if p.get("probe") == "sequential_read" and p.get("label") == "cache_front"),
        {},
    )
    sd_rt = float(baseline_sd.get("realtime_factor") or 0)
    cache_rt = float(baseline_cache.get("realtime_factor") or 0)
    if read_sd.get("mb_s") and read_cache.get("mb_s"):
        if float(read_sd["mb_s"]) < float(read_cache["mb_s"]) * 0.5 and cache_rt > sd_rt * 1.1:
            return "sd_read_bandwidth"
    avg_rt = sum(float(s.get("realtime_factor") or 0) for s in segments) / max(len(segments), 1)
    if avg_rt >= 3.0:
        return "bench3_slowness_likely_contention_not_graph_use_stage_or_single_worker"
    if sd_rt and cache_rt and cache_rt > sd_rt * 1.15:
        return "sd_io_limits_multi_input_encode"
    return "investigate_wall_time_vs_ffmpeg_speed"


def _write_latest_md(results: dict[str, Any], bottleneck: str) -> None:
    lines = [
        "# Bench4 — узкое место пайплайна (внутренний кэш)",
        "",
        f"Записано: {results['recorded_at']}",
        f"Поездка: trip {results['trip_index']}, {results['duration_s']:.0f} с видео",
        "",
        "## Итог",
        "",
        f"- **Узкое место (эвристика):** {bottleneck}",
        f"- **Средний realtime× (encode из кэша):** {results.get('avg_realtime_factor')}",
        f"- Stage: {results['stage'].get('mb_s')} MB/s, {results['stage'].get('wall_s')} с",
        f"- Concat: {results['concat'].get('wall_s')} с",
        "",
        "## Сравнение с прошлыми бенчами",
        "",
        f"- bench3 encode ~{results['refs']['bench3_rt']}×",
        f"- минутный duo bench ~{results['refs']['minute_bench_rt']}×",
        "",
        "См. `results_latest.json`, `bench4_run.log`, `host_encode_latest.svg`.",
    ]
    (OUTPUT_BENCH4_DIR / "LATEST.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _finalize(results: dict[str, Any], duo_path: Path) -> None:
    dest = bench4_publish_on_media()
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(duo_path, dest / duo_path.name)
    for name in ("results_latest.json", "LATEST.md", "bench4_run.log", "host_encode_latest.svg", "status.json"):
        src = OUTPUT_BENCH4_DIR / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    _log(f"published artifacts to {dest}")
    cache = bench4_cache_root()
    if cache.is_dir():
        shutil.rmtree(cache)
        _log(f"cleared bench4 cache {cache}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Bench4 pipeline diagnostics")
    ap.add_argument("--no-clear-old", action="store_true", help="Keep bench/bench2 cache dirs")
    ap.add_argument("--no-finalize", action="store_true", help="Keep internal cache, skip Kingston copy")
    args = ap.parse_args()
    return run_bench(clear_cache=not args.no_clear_old, finalize=not args.no_finalize)


if __name__ == "__main__":
    raise SystemExit(main())