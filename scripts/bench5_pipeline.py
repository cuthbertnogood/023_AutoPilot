#!/usr/bin/env python3
"""Bench5: fast SD harvest via Data spill buffer, then encode from Kingston."""

from __future__ import annotations

import argparse
import dataclasses
import json
import queue
import shutil
import sys
import threading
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
from autopilot.planner import _filter_slots, plan_pass, write_manifest  # noqa: E402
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
from autopilot_paths import (  # noqa: E402
    autopilot_registry_clone,
    configured_media_root,
    require_media_root_mounted,
    sd_card_mount,
)
from bench5_work import (  # noqa: E402
    BUFFER_CAP_D_GIB,
    COPY_CHUNK,
    DATA_RESERVE_GIB,
    OUTPUT_BENCH5_DIR,
    PROBE_WRITE_GIB,
    Bench5State,
    bench5_cache_root,
    bench5_encode_dir,
    bench5_originals_dir,
    bench5_publish_on_media,
    bench5_spill_dir,
    bench5_staged_dir,
    copy_file_counted,
    internal_disk_id,
    kingston_disk_id,
    mb_s,
    pause_reason,
    sd_disk_id,
    status_path,
    volume_info,
    volume_row,
    write_results,
)
from bench_host_stats import HostMonitor, write_phase_svg  # noqa: E402

HARVEST_LABELS = {
    "A": "SD → Data",
    "B": "SD → Kingston",
    "C": "spill (без потолка)",
    "D": "spill (буфер 4 GiB)",
}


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
        front = dataclasses.replace(s.front, path=staged_dir / s.front.name) if s.front else None
        back = dataclasses.replace(s.back, path=staged_dir / s.back.name) if s.back else None
        out.append(dataclasses.replace(s, front=front, back=back))
    return out


def _wipe_dir(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def build_inventory(slots: list[Slot]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    clips: list[dict[str, Any]] = []
    seen: set[str] = set()
    front_b = back_b = 0
    for s in slots:
        for clip in (s.front, s.back):
            if not clip or clip.name in seen:
                continue
            seen.add(clip.name)
            size = _file_bytes(clip.path)
            if clip.camera == "Front":
                front_b += size
            else:
                back_b += size
            clips.append(
                {
                    "name": clip.name,
                    "camera": clip.camera,
                    "seq": clip.seq,
                    "duration_s": clip.duration_s,
                    "bytes": size,
                    "sd_path": str(clip.path),
                    "location": "sd",
                    "copy_s": None,
                    "copy_mb_s": None,
                    "drain_s": None,
                    "drain_mb_s": None,
                    "dest_path": None,
                }
            )
    clips.sort(key=lambda c: (c["seq"], 0 if c["camera"] == "Front" else 1))
    summary = {
        "files": len(clips),
        "front_bytes": front_b,
        "back_bytes": back_b,
        "bytes": front_b + back_b,
        "duration_s": sum(s.duration_s for s in slots),
    }
    return clips, summary


def volumes_snapshot(*, trip_files: int = 0, trip_bytes: int = 0) -> list[dict[str, Any]]:
    sd = Path(sd_card_mount())
    data = bench5_cache_root()
    media = bench5_publish_on_media()
    sd_row = {
        "key": "sd",
        "label": "Оригиналы на SD",
        "mount": str(sd),
        "bench_dir": str(sd),
        "files": trip_files,
        "bytes": trip_bytes,
        **volume_info(sd),
    }
    return [
        sd_row,
        volume_row("data_spill", data, bench5_spill_dir(), "Буфер Data (spill)"),
        volume_row("data_staged", data, bench5_staged_dir(), "Stage Data (harvest A)"),
        volume_row("kingston_originals", media, bench5_originals_dir(), "Оригиналы на Kingston"),
        volume_row("kingston_work", media, bench5_encode_dir(), "Сегменты / дуо Kingston"),
    ]


def refresh_volumes(state: Bench5State) -> None:
    inv = state.doc.get("inventory") or {}
    state.doc["volumes"] = volumes_snapshot(
        trip_files=int(inv.get("files") or 0),
        trip_bytes=int(inv.get("bytes") or 0),
    )


def sequential_read(path: Path, *, label: str) -> dict[str, Any]:
    size = path.stat().st_size
    t0 = time.perf_counter()
    read = 0
    with path.open("rb") as f:
        while True:
            block = f.read(COPY_CHUNK)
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
        "mb_s": mb_s(read, wall),
        "chunk": COPY_CHUNK,
    }


def sequential_write(dest: Path, *, nbytes: int, label: str) -> dict[str, Any]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    buf = b"\0" * COPY_CHUNK
    written = 0
    t0 = time.perf_counter()
    with dest.open("wb") as f:
        while written < nbytes:
            n = min(COPY_CHUNK, nbytes - written)
            f.write(buf[:n])
            written += n
        f.flush()
        import os

        os.fsync(f.fileno())
    wall = time.perf_counter() - t0
    dest.unlink(missing_ok=True)
    return {
        "probe": "sequential_write",
        "label": label,
        "path": str(dest),
        "bytes": written,
        "wall_s": round(wall, 3),
        "mb_s": mb_s(written, wall),
        "chunk": COPY_CHUNK,
    }


def _update_clip(state: Bench5State, name: str, **fields: Any) -> None:
    for clip in state.doc.get("clips") or []:
        if clip.get("name") == name:
            clip.update(fields)
            return


def _harvest_bottleneck(run: dict[str, Any], baseline_a: dict[str, Any] | None) -> str:
    hid = run.get("id")
    mb = float(run.get("mb_s") or 0)
    eject = float(run.get("time_to_eject_s") or run.get("wall_s") or 0)
    pause = float(run.get("pause_s") or 0)
    drain = float(run.get("drain_wall_s") or 0)
    a_mb = float((baseline_a or {}).get("mb_s") or 0)
    a_eject = float((baseline_a or {}).get("time_to_eject_s") or 0)
    if hid == "A":
        if mb >= 90:
            return "sd_read"
        return "data_write_or_sd_read"
    if hid == "B":
        if a_mb and mb < a_mb * 0.7:
            return "kingston_write"
        if mb >= 90:
            return "sd_read"
        return "kingston_write"
    if hid == "C":
        if a_eject and eject <= a_eject * 1.15 and drain > eject * 1.1:
            return "card_free_kingston_drain_tail"
        if a_mb and mb < a_mb * 0.7:
            return "spill_slower_than_data_copy"
        return "spill_keeps_sd_pace"
    if pause > eject * 0.15:
        return "buffer_cap_stalls_sd"
    return "spill_cap_keeps_up"


def harvest_direct(
    state: Bench5State,
    hid: str,
    paths: list[Path],
    dest: Path,
    *,
    dest_key: str,
    host: HostMonitor | None = None,
) -> dict[str, Any]:
    _wipe_dir(dest)
    for clip in state.doc.get("clips") or []:
        clip["location"] = "sd"
        clip["copy_s"] = None
        clip["copy_mb_s"] = None
        clip["drain_s"] = None
        clip["drain_mb_s"] = None
        clip["dest_path"] = None
    state.doc["card_ejectable"] = False
    state.doc["phase"] = f"harvest_{hid}"
    state.doc["harvest"] = {
        "id": hid,
        "label": HARVEST_LABELS[hid],
        "paused": False,
        "pause_reason": None,
        "pause_s": 0,
        "files_done": 0,
        "files_total": len(paths),
        "bytes_done": 0,
        "bytes_total": sum(_file_bytes(p) for p in paths),
    }
    state.event(f"harvest {hid} start {HARVEST_LABELS[hid]} dest={dest}")
    t0 = time.perf_counter()
    per_file: list[dict[str, Any]] = []
    total = 0
    rates: list[float] = []
    for i, src in enumerate(paths, 1):
        size = _file_bytes(src)

        def on_prog(done: int, sz: int, elapsed: float, *, _src=src, _i=i) -> None:
            state.doc["transfer"] = {
                "step": f"copy SD→{dest_key}",
                "name": _src.name,
                "from_path": str(_src),
                "to_path": str(dest / _src.name),
                "bytes_done": done,
                "bytes_total": sz,
                "mb_s": mb_s(done, elapsed),
            }
            harv = state.doc["harvest"]
            harv["bytes_done"] = total + done
            harv["files_done"] = _i - 1
            harv["pct"] = int((total + done) / max(harv["bytes_total"], 1) * 99)
            harv["sd"] = {
                "bytes_done": total + done,
                "mb_s": mb_s(total + done, time.perf_counter() - t0),
                "file": _src.name,
            }
            refresh_volumes(state)
            if host:
                state.doc["host_live"] = host.current
            state.flush()

        rec = copy_file_counted(src, dest / src.name, on_progress=on_prog)
        rec["src_volume"] = "sd"
        rec["dst_volume"] = dest_key
        total += rec["bytes"]
        rates.append(rec["mb_s"])
        per_file.append(rec)
        loc = "data" if dest_key == "data" else "kingston"
        _update_clip(
            state,
            src.name,
            location=loc,
            copy_s=rec["copy_s"],
            copy_mb_s=rec["mb_s"],
            dest_path=rec["dst"],
        )
        state.event(
            f"harvest {hid} copy {src.name} {rec['bytes']}B {rec['copy_s']}s {rec['mb_s']} MB/s dest={dest_key}"
        )
    wall = time.perf_counter() - t0
    summary = {
        "id": hid,
        "label": HARVEST_LABELS[hid],
        "state": "done",
        "files": len(paths),
        "bytes": total,
        "wall_s": round(wall, 3),
        "time_to_eject_s": round(wall, 3),
        "mb_s": mb_s(total, wall),
        "min_mb_s": round(min(rates), 2) if rates else 0,
        "avg_mb_s": round(sum(rates) / len(rates), 2) if rates else 0,
        "max_mb_s": round(max(rates), 2) if rates else 0,
        "pause_s": 0,
        "drain_wall_s": 0,
        "dest": str(dest),
        "dest_key": dest_key,
        "per_file": per_file,
    }
    state.doc["card_ejectable"] = True
    state.doc["harvest"]["pct"] = 100
    state.doc["harvest"]["files_done"] = len(paths)
    state.doc["harvest"]["bytes_done"] = total
    state.event(f"harvest {hid} card_ejectable wall={wall:.1f}s bytes={total}")
    state.event(f"harvest {hid} done {summary['mb_s']} MB/s")
    return summary


def harvest_spill(
    state: Bench5State,
    hid: str,
    paths: list[Path],
    *,
    cap_bytes: int | None,
    host: HostMonitor | None = None,
) -> dict[str, Any]:
    spill = bench5_spill_dir()
    originals = bench5_originals_dir()
    _wipe_dir(spill)
    _wipe_dir(originals)
    for clip in state.doc.get("clips") or []:
        clip["location"] = "sd"
        clip["copy_s"] = None
        clip["copy_mb_s"] = None
        clip["drain_s"] = None
        clip["drain_mb_s"] = None
        clip["dest_path"] = None
    bytes_total = sum(_file_bytes(p) for p in paths)
    reserve = int(DATA_RESERVE_GIB * 1024**3)
    lock = threading.Lock()
    cond = threading.Condition(lock)
    buf_bytes = 0
    buf_files = 0
    q: queue.Queue[str | None] = queue.Queue()
    errors: list[BaseException] = []
    pause_s = 0.0
    overlap_s = 0.0
    drain_bytes = 0
    drain_files = 0
    copy_bytes = 0
    copy_files = 0
    paused = False
    pause_why: str | None = None
    drain_done = threading.Event()
    t0 = time.perf_counter()
    copy_alive = True
    drain_t0: list[float] = [0.0]
    drain_wall_holder: list[float] = [0.0]
    per_file: list[dict[str, Any]] = []
    drain_files_log: list[dict[str, Any]] = []

    state.doc["card_ejectable"] = False
    state.doc["phase"] = f"harvest_{hid}"
    state.event(
        f"harvest {hid} start {HARVEST_LABELS[hid]} cap={cap_bytes} reserve={DATA_RESERVE_GIB}GiB"
    )

    def snapshot(*, current: str | None = None, step: str | None = None) -> None:
        elapsed = time.perf_counter() - t0
        data_free = int(volume_info(bench5_cache_root()).get("free_bytes") or 0)
        state.doc["harvest"] = {
            "id": hid,
            "label": HARVEST_LABELS[hid],
            "paused": paused,
            "pause_reason": pause_why,
            "pause_s": round(pause_s, 3),
            "overlap_s": round(overlap_s, 3),
            "files_done": copy_files,
            "files_total": len(paths),
            "bytes_done": copy_bytes,
            "bytes_total": bytes_total,
            "pct": int(copy_bytes / max(bytes_total, 1) * 99),
            "sd": {
                "bytes_done": copy_bytes,
                "mb_s": mb_s(copy_bytes, elapsed),
                "file": current,
            },
            "buffer": {
                "files": buf_files,
                "bytes": buf_bytes,
                "cap_bytes": cap_bytes,
                "data_free_bytes": data_free,
            },
            "drain": {
                "bytes_done": drain_bytes,
                "files_done": drain_files,
                "queue": max(buf_files, 0),
                "lag_bytes": max(copy_bytes - drain_bytes, 0),
                "mb_s": mb_s(drain_bytes, elapsed),
            },
        }
        refresh_volumes(state)
        if host:
            state.doc["host_live"] = host.current
        state.flush()

    def drain_loop() -> None:
        nonlocal drain_bytes, drain_files, buf_bytes, buf_files, overlap_s
        drain_t0[0] = time.perf_counter()
        try:
            while True:
                name = q.get()
                if name is None:
                    break
                src = spill / name
                dst = originals / name
                rec = copy_file_counted(src, dst)
                src.unlink(missing_ok=True)
                with cond:
                    buf_bytes = max(0, buf_bytes - rec["bytes"])
                    buf_files = max(0, buf_files - 1)
                    drain_bytes += rec["bytes"]
                    drain_files += 1
                    if copy_alive:
                        overlap_s = time.perf_counter() - t0
                    cond.notify_all()
                _update_clip(
                    state,
                    name,
                    location="kingston",
                    drain_s=rec["copy_s"],
                    drain_mb_s=rec["mb_s"],
                    dest_path=rec["dst"],
                )
                drain_files_log.append({**rec, "src_volume": "data", "dst_volume": "kingston"})
                state.event(
                    f"harvest {hid} drain {name} {rec['bytes']}B {rec['copy_s']}s "
                    f"{rec['mb_s']} MB/s dest=kingston"
                )
                if buf_files == 0:
                    state.event(f"harvest {hid} drain_caught_up")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            state.event(f"harvest {hid} drain error {exc}")
        finally:
            drain_wall_holder[0] = time.perf_counter() - drain_t0[0]
            drain_done.set()

    worker = threading.Thread(target=drain_loop, name="bench5-drain", daemon=True)
    worker.start()

    try:
        for src in paths:
            if errors:
                raise errors[0]
            size = _file_bytes(src)
            while True:
                data_free = int(volume_info(bench5_cache_root()).get("free_bytes") or 0)
                with cond:
                    why = pause_reason(buf_bytes, cap_bytes, data_free, reserve)
                    if why is None:
                        if paused:
                            state.event(f"harvest {hid} sd_resume after {pause_s:.1f}s")
                        paused = False
                        pause_why = None
                        break
                    if not paused:
                        paused = True
                        pause_why = why
                        state.event(f"harvest {hid} sd_pause reason={why} buffer={buf_bytes}")
                    wait_t0 = time.perf_counter()
                    cond.wait(timeout=1.0)
                    pause_s += time.perf_counter() - wait_t0
                snapshot(current=src.name, step="pause SD")
            state.doc["transfer"] = {
                "step": "copy SD→буфер",
                "name": src.name,
                "from_path": str(src),
                "to_path": str(spill / src.name),
                "bytes_done": 0,
                "bytes_total": size,
                "mb_s": 0,
            }

            def on_prog(done: int, sz: int, elapsed: float, *, _src=src) -> None:
                state.doc["transfer"] = {
                    "step": "copy SD→буфер",
                    "name": _src.name,
                    "from_path": str(_src),
                    "to_path": str(spill / _src.name),
                    "bytes_done": done,
                    "bytes_total": sz,
                    "mb_s": mb_s(done, elapsed),
                }
                snapshot(current=_src.name)

            rec = copy_file_counted(src, spill / src.name, on_progress=on_prog)
            rec["src_volume"] = "sd"
            rec["dst_volume"] = "data"
            per_file.append(rec)
            with cond:
                buf_bytes += rec["bytes"]
                buf_files += 1
                copy_bytes += rec["bytes"]
                copy_files += 1
            _update_clip(
                state,
                src.name,
                location="buffer",
                copy_s=rec["copy_s"],
                copy_mb_s=rec["mb_s"],
                dest_path=str(spill / src.name),
            )
            q.put(src.name)
            state.event(
                f"harvest {hid} copy {src.name} {rec['bytes']}B {rec['copy_s']}s "
                f"{rec['mb_s']} MB/s dest=spill"
            )
            snapshot(current=src.name)
        copy_alive = False
        eject_s = time.perf_counter() - t0
        state.doc["card_ejectable"] = True
        state.event(f"harvest {hid} card_ejectable wall={eject_s:.1f}s bytes={copy_bytes}")
        q.put(None)
        while not drain_done.wait(timeout=1.0):
            snapshot(current=None, step="drain Kingston")
        worker.join()
        if errors:
            raise errors[0]
    except BaseException:
        q.put(None)
        worker.join(timeout=5)
        raise

    wall = time.perf_counter() - t0
    rates = [f["mb_s"] for f in per_file]
    summary = {
        "id": hid,
        "label": HARVEST_LABELS[hid],
        "state": "done",
        "files": len(paths),
        "bytes": copy_bytes,
        "wall_s": round(wall, 3),
        "time_to_eject_s": round(eject_s, 3),
        "mb_s": mb_s(copy_bytes, eject_s),
        "min_mb_s": round(min(rates), 2) if rates else 0,
        "avg_mb_s": round(sum(rates) / len(rates), 2) if rates else 0,
        "max_mb_s": round(max(rates), 2) if rates else 0,
        "pause_s": round(pause_s, 3),
        "overlap_s": round(overlap_s, 3),
        "drain_wall_s": round(drain_wall_holder[0], 3),
        "drain_mb_s": mb_s(drain_bytes, drain_wall_holder[0]),
        "cap_bytes": cap_bytes,
        "dest": str(originals),
        "dest_key": "kingston",
        "per_file": per_file,
        "drain_files": drain_files_log,
    }
    state.doc["harvest"]["pct"] = 100
    state.event(
        f"harvest {hid} done eject={eject_s:.1f}s drain={drain_wall_holder[0]:.1f}s "
        f"pause={pause_s:.1f}s sd={summary['mb_s']} MB/s"
    )
    return summary


def encode_segment_logged(
    slots: list[Slot],
    seg: Any,
    out_path: Path,
    *,
    fps: int,
    bitrate: str,
    input_source: str,
    state: Bench5State,
    host: HostMonitor | None = None,
) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    state.doc["phase"] = "encode"
    state.doc["encode"] = {
        "segment_id": seg.id,
        "input_source": input_source,
        "state": "running",
        "pct": 0,
    }
    state.flush()

    def on_progress(pct: int, elapsed: float) -> None:
        state.doc["encode"] = {
            "segment_id": seg.id,
            "input_source": input_source,
            "state": "running",
            "pct": pct,
            "elapsed_s": round(elapsed, 1),
        }
        refresh_volumes(state)
        if host:
            state.doc["host_live"] = host.current
        state.flush()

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
    in_bytes = 0
    in_names: list[str] = []
    for slot in slots:
        for clip in (slot.front, slot.back):
            if clip and clip.name not in in_names:
                in_names.append(clip.name)
                in_bytes += _file_bytes(clip.path)
    metrics["input_names"] = in_names
    metrics["input_bytes"] = in_bytes
    metrics["output_path"] = str(out_path)
    state.event(
        f"encode {seg.id} {input_source} rt={metrics.get('realtime_factor')} "
        f"speed={metrics.get('speed')} in={metrics.get('input_count')} "
        f"out={metrics.get('output_bytes')}"
    )
    log_seg = out_path.parent / f"{seg.id}.{input_source}.metrics.json"
    log_seg.write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    slim = {k: v for k, v in metrics.items() if k != "stderr"}
    return slim


def _write_latest_md(results: dict[str, Any]) -> None:
    runs = results.get("harvest") or []
    lines = [
        "# Bench5 — быстрый съём с SD (spill)",
        "",
        f"Записано: {results.get('recorded_at')}",
        f"Поездка: **trip {results.get('trip_index')}**, "
        f"{results.get('duration_s', 0):.0f} с, без YouTube/реестра.",
        "",
        "## Harvest A–D",
        "",
        "| Run | Wall | Time-to-eject | SD MB/s | Pause SD | Drain | Узкое место |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for run in runs:
        lines.append(
            f"| {run.get('id')} {run.get('label')} | {run.get('wall_s')} с | "
            f"{run.get('time_to_eject_s')} с | {run.get('mb_s')} | "
            f"{run.get('pause_s')} с | {run.get('drain_wall_s')} с | {run.get('bottleneck')} |"
        )
    enc = results.get("encode") or {}
    duo = results.get("duo") or {}
    lines += [
        "",
        "## Encode с Kingston",
        "",
        f"- Средний realtime×: **{enc.get('avg_realtime_factor')}** (bench4 кэш 3.82×)",
        f"- Concat: {duo.get('wall_s')} с, {duo.get('bytes')} байт",
        f"- Сжатие дуо / оригиналы: {duo.get('compression')}",
        f"- Encode bottleneck: {enc.get('bottleneck')}",
        "",
        "## Рекомендация",
        "",
        results.get("recommendation") or "—",
        "",
        "Артефакты: `results_latest.json`, `bench5_run.log`; "
        f"копия на Kingston: `{bench5_publish_on_media()}`.",
        "",
        "Дашборд: `python3 scripts/bench5_web.py --ensure --open` → "
        "http://127.0.0.1:8796/bench5.html",
        "",
    ]
    (OUTPUT_BENCH5_DIR / "LATEST.md").write_text("\n".join(lines), encoding="utf-8")


def _recommendation(runs: list[dict[str, Any]], avg_rt: float) -> str:
    by_id = {r["id"]: r for r in runs}
    a = by_id.get("A") or {}
    b = by_id.get("B") or {}
    c = by_id.get("C") or {}
    d = by_id.get("D") or {}
    bits: list[str] = []
    if b and a and float(b.get("mb_s") or 0) < float(a.get("mb_s") or 0) * 0.7:
        bits.append("Прямой copy на Kingston медленнее Data: узкое место — запись XS2000.")
    if c and a and float(c.get("time_to_eject_s") or 0) <= float(a.get("time_to_eject_s") or 1) * 1.15:
        bits.append("Spill без потолка освобождает карту так же быстро, как stage на Data.")
    if d and float(d.get("pause_s") or 0) > float(d.get("time_to_eject_s") or 1) * 0.15:
        bits.append("С потолком 4 GiB SD ждёт drain; на полной карте time-to-eject вырастет.")
    if avg_rt and avg_rt < 3.0:
        bits.append("Encode с Kingston заметно ниже 3.82× — смотреть чтение Kingston, не harvest.")
    elif avg_rt:
        bits.append("Encode с Kingston в том же порядке, что bench4 из кэша.")
    bits.append("Для прода: spill Data→Kingston, один worker, YouTube после съёма карты.")
    return " ".join(bits)


def _finalize(results: dict[str, Any], *, keep_originals: bool) -> None:
    dest = bench5_publish_on_media()
    dest.mkdir(parents=True, exist_ok=True)
    for name in (
        "results_latest.json",
        "LATEST.md",
        "bench5_run.log",
        "status.json",
        "host_harvest_latest.svg",
        "host_encode_latest.svg",
    ):
        src = OUTPUT_BENCH5_DIR / name
        if src.is_file():
            shutil.copy2(src, dest / name)
    if not keep_originals:
        orig = bench5_originals_dir()
        if orig.is_dir():
            shutil.rmtree(orig)
    cache = bench5_cache_root()
    if cache.is_dir():
        shutil.rmtree(cache)


def run_bench(
    *,
    runs: str = "A,B,C,D",
    skip_encode: bool = False,
    finalize: bool = True,
    keep_originals: bool = False,
) -> int:
    mount = Path(sd_card_mount())
    if not mount.is_dir():
        print("SD card not mounted", flush=True)
        return 1
    require_media_root_mounted()
    OUTPUT_BENCH5_DIR.mkdir(parents=True, exist_ok=True)
    wanted = {x.strip().upper() for x in runs.split(",") if x.strip()}
    log = OUTPUT_BENCH5_DIR / "bench5_run.log"
    if log.is_file() and wanted >= {"A", "B", "C", "D"}:
        log.unlink()
    bench5_cache_root().mkdir(parents=True, exist_ok=True)
    data_free = volume_info(bench5_cache_root())
    if (data_free.get("free_gb") or 0) < DATA_RESERVE_GIB:
        print(f"Need {DATA_RESERVE_GIB} GiB free on Data, have {data_free.get('free_gb')}", flush=True)
        return 1

    prior_runs: list[dict[str, Any]] = []
    try:
        from autopilot.io_util import read_json

        prior_runs = [
            r
            for r in (read_json(status_path()).get("harvest_runs") or [])
            if r.get("state") == "done" and r.get("id") not in wanted
        ]
    except (OSError, ValueError, TypeError):
        prior_runs = []
    state = Bench5State()
    state.doc["sd_mount"] = str(mount)
    state.doc["cache_root"] = str(bench5_cache_root())
    state.doc["media_root"] = str(configured_media_root())
    if prior_runs:
        state.doc["harvest_runs"] = [
            {k: v for k, v in r.items() if k not in ("per_file", "drain_files")} for r in prior_runs
        ]
    state.event("bench5 resume" if wanted != {"A", "B", "C", "D"} else "bench5 start")

    repo = autopilot_registry_clone()
    pull_ff_only(repo)
    published = load_published_clip_names(repo)
    manifest = plan_pass(
        mount,
        published,
        pass_id="bench5",
        profile="fast",
        privacy="private",
        modes=("Normal",),
        max_trips=1,
    )
    if not manifest.publications:
        state.event("No unpublished Normal clips to plan")
        return 1
    pub = manifest.publications[0]
    write_manifest(manifest, bench5_encode_dir())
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
        state.event(f"No slots for trips {sorted(trip_idxs)}")
        return 1
    trip_idx = pub.segments[0].trip_index
    clip_paths = _clip_paths_from_slots(slots_sd)
    inv_clips, inv = build_inventory(slots_sd)
    state.doc["trip_index"] = trip_idx
    state.doc["duration_s"] = pub.duration_s
    state.doc["segments_plan"] = len(pub.segments)
    state.doc["clips"] = inv_clips
    state.doc["inventory"] = inv
    refresh_volumes(state)
    state.doc["phase"] = "probes"
    state.event(
        f"trip {trip_idx} {inv['files']} files {inv['bytes'] / 1024**3:.2f} GiB "
        f"{pub.duration_s:.0f}s segs={len(pub.segments)}"
    )
    state.flush()

    sample = slots_sd[0]
    assert sample.front
    probes = [
        sequential_read(sample.front.path, label="sd_front"),
        sequential_write(
            bench5_originals_dir() / "_probe_write.bin",
            nbytes=int(PROBE_WRITE_GIB * 1024**3),
            label="kingston_1gib",
        ),
    ]
    for p in probes:
        state.event(f"probe {p['label']} {p['mb_s']} MB/s wall={p['wall_s']}s")

    monitor = HostMonitor(
        watch_path=bench5_cache_root(),
        disk=sd_disk_id(),
        disk_secondary=internal_disk_id(),
        disk_tertiary=kingston_disk_id(),
    )
    monitor.start()
    harvest_runs: list[dict[str, Any]] = list(prior_runs)
    baseline_a: dict[str, Any] | None = next((r for r in harvest_runs if r.get("id") == "A"), None)
    if harvest_runs:
        state.doc["harvest_runs"] = [
            {k: v for k, v in r.items() if k not in ("per_file", "drain_files")} for r in harvest_runs
        ]
        state.flush()
    try:
        if "A" in wanted:
            run = harvest_direct(
                state, "A", clip_paths, bench5_staged_dir(), dest_key="data", host=monitor
            )
            run["bottleneck"] = _harvest_bottleneck(run, None)
            harvest_runs.append(run)
            baseline_a = run
            state.doc["harvest_runs"] = [{k: v for k, v in r.items() if k != "per_file"} for r in harvest_runs]
            state.flush()
            _wipe_dir(bench5_staged_dir())
        if "B" in wanted:
            run = harvest_direct(
                state, "B", clip_paths, bench5_originals_dir(), dest_key="kingston", host=monitor
            )
            run["bottleneck"] = _harvest_bottleneck(run, baseline_a)
            harvest_runs.append(run)
            state.doc["harvest_runs"] = [{k: v for k, v in r.items() if k != "per_file"} for r in harvest_runs]
            state.flush()
            _wipe_dir(bench5_originals_dir())
        if "C" in wanted:
            run = harvest_spill(state, "C", clip_paths, cap_bytes=None, host=monitor)
            run["bottleneck"] = _harvest_bottleneck(run, baseline_a)
            harvest_runs.append(run)
            state.doc["harvest_runs"] = [
                {k: v for k, v in r.items() if k not in ("per_file", "drain_files")} for r in harvest_runs
            ]
            state.flush()
            _wipe_dir(bench5_originals_dir())
            _wipe_dir(bench5_spill_dir())
        if "D" in wanted:
            cap = int(BUFFER_CAP_D_GIB * 1024**3)
            run = harvest_spill(state, "D", clip_paths, cap_bytes=cap, host=monitor)
            run["bottleneck"] = _harvest_bottleneck(run, baseline_a)
            harvest_runs.append(run)
            state.doc["harvest_runs"] = [
                {k: v for k, v in r.items() if k not in ("per_file", "drain_files")} for r in harvest_runs
            ]
            state.flush()
    finally:
        host_harvest = monitor.stop()
        write_phase_svg(
            "bench5_harvest",
            host_harvest.get("series") or [],
            OUTPUT_BENCH5_DIR / "host_harvest_latest.svg",
        )

    encode_metrics: list[dict[str, Any]] = []
    concat_stats: dict[str, Any] = {}
    avg_rt = 0.0
    encode_host: dict[str, Any] = {}
    if not skip_encode:
        orig = bench5_originals_dir()
        missing = [p for p in clip_paths if not (orig / p.name).is_file()]
        if missing:
            state.event(f"encode skipped, missing originals e.g. {missing[0].name}")
        else:
            slots_k = _remap_slots(slots_sd, orig)
            enc_dir = bench5_encode_dir()
            (enc_dir / "segments").mkdir(parents=True, exist_ok=True)
            enc_mon = HostMonitor(
                watch_path=orig,
                disk=kingston_disk_id(),
            )
            enc_mon.start()
            try:
                for seg in pub.segments:
                    slots = slots_for_segment(slots_k, seg)
                    out = enc_dir / "segments" / Path(seg.path).name
                    m = encode_segment_logged(
                        slots,
                        seg,
                        out,
                        fps=fps,
                        bitrate=manifest.bitrate,
                        input_source="kingston",
                        state=state,
                        host=enc_mon,
                    )
                    encode_metrics.append(m)
                    segs_ui = list(state.doc.get("segments") or [])
                    segs_ui.append(
                        {
                            "id": seg.id,
                            "duration_s": seg.duration_s,
                            "input_count": m.get("input_count"),
                            "input_bytes": m.get("input_bytes"),
                            "output_bytes": m.get("output_bytes"),
                            "realtime_factor": m.get("realtime_factor"),
                            "speed": m.get("speed"),
                            "path": str(out),
                        }
                    )
                    state.doc["segments"] = segs_ui
                    state.flush()
                duo_path = enc_dir / pub.output_rel
                t0 = time.perf_counter()
                seg_paths = [enc_dir / "segments" / Path(s.path).name for s in pub.segments]
                state.doc["phase"] = "concat"
                state.doc["transfer"] = {
                    "step": "concat −c copy",
                    "name": duo_path.name,
                    "from_path": str(enc_dir / "segments"),
                    "to_path": str(duo_path),
                }
                state.flush()
                concat_publication(seg_paths, duo_path)
                concat_s = time.perf_counter() - t0
                duo_bytes = _file_bytes(duo_path)
                orig_bytes = inv["bytes"]
                concat_stats = {
                    "wall_s": round(concat_s, 3),
                    "bytes": duo_bytes,
                    "path": str(duo_path),
                    "compression": round(duo_bytes / orig_bytes, 4) if orig_bytes else None,
                }
                state.doc["duo"] = concat_stats
                state.event(f"concat done in {concat_s:.1f}s size={duo_bytes}")
            finally:
                encode_host = enc_mon.stop()
                write_phase_svg(
                    "bench5_encode",
                    encode_host.get("series") or [],
                    OUTPUT_BENCH5_DIR / "host_encode_latest.svg",
                )
            rt_vals = [float(m["realtime_factor"]) for m in encode_metrics if m.get("realtime_factor")]
            avg_rt = sum(rt_vals) / len(rt_vals) if rt_vals else 0.0

    encode_bn = "skipped"
    if encode_metrics:
        encode_bn = "kingston_encode_ok" if avg_rt >= 3.0 else "kingston_encode_slower_than_bench4"

    rec = _recommendation(harvest_runs, avg_rt)
    results = {
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pass_id": "bench5",
        "trip_index": trip_idx,
        "duration_s": pub.duration_s,
        "inventory": inv,
        "probes": probes,
        "harvest": harvest_runs,
        "encode": {
            "segments": encode_metrics,
            "avg_realtime_factor": round(avg_rt, 3) if encode_metrics else None,
            "bottleneck": encode_bn,
            "host_stats": encode_host,
        },
        "duo": concat_stats,
        "host_harvest": host_harvest,
        "refs": {"bench4_cache_rt": 3.82, "bench3_rt": 1.63},
        "recommendation": rec,
    }
    write_results(results)
    _write_latest_md(results)
    state.doc["phase"] = "done"
    state.doc["recommendation"] = rec
    state.doc["duo"] = concat_stats
    state.doc["avg_rt"] = round(avg_rt, 3) if encode_metrics else None
    refresh_volumes(state)
    state.event("bench5 done")
    if finalize:
        _finalize(results, keep_originals=keep_originals)
        state.event(f"published artifacts to {bench5_publish_on_media()}")
        refresh_volumes(state)
        state.flush()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Bench5 SD harvest + Kingston encode")
    ap.add_argument("--runs", default="A,B,C,D", help="Harvest ids, comma-separated")
    ap.add_argument("--skip-encode", action="store_true")
    ap.add_argument("--no-finalize", action="store_true")
    ap.add_argument("--keep-originals", action="store_true")
    args = ap.parse_args()
    return run_bench(
        runs=args.runs,
        skip_encode=args.skip_encode,
        finalize=not args.no_finalize,
        keep_originals=args.keep_originals,
    )


if __name__ == "__main__":
    raise SystemExit(main())
