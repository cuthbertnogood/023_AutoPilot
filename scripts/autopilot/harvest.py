"""SD harvest: spill on Data, drain to Kingston, card-ejectable as soon as SD is copied."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from autopilot.io_util import atomic_write_json, read_json
from autopilot.timeline import ParsedClip, Slot, parse_clip_path
from autopilot_paths import bench_cache_root

DATA_RESERVE_GIB = 25.0
COPY_CHUNK = 8 * 1024 * 1024
HARVEST_NAME = "harvest.json"


def spill_dir(pass_id: str) -> Path:
    return bench_cache_root() / "autopilot" / pass_id / "spill"


def originals_dir(pass_dir: Path) -> Path:
    return pass_dir / "originals"


def harvest_path(pass_dir: Path) -> Path:
    return pass_dir / HARVEST_NAME


def pause_reason(
    buffer_bytes: int,
    cap_bytes: int | None,
    data_free_bytes: int,
    reserve_bytes: int,
) -> str | None:
    if cap_bytes is not None and buffer_bytes >= cap_bytes:
        return "buffer_cap"
    if data_free_bytes < reserve_bytes:
        return "data_reserve"
    return None


def mb_s(nbytes: int, wall_s: float) -> float:
    if wall_s <= 0:
        return 0.0
    return round((nbytes / (1024**2)) / wall_s, 2)


def enrich_harvest_eject(
    harvest: dict[str, Any],
    *,
    copy_t0: float | None = None,
) -> dict[str, Any]:
    """Fill elapsed_s / eta_s: seconds until the SD card can be ejected."""
    out = dict(harvest)
    elapsed: float | None = None
    if out.get("time_to_eject_s") is not None:
        elapsed = float(out["time_to_eject_s"])
    elif copy_t0 is not None:
        elapsed = time.perf_counter() - copy_t0
    elif out.get("elapsed_s") is not None:
        elapsed = float(out["elapsed_s"])
    out["elapsed_s"] = round(elapsed, 1) if elapsed is not None else None
    if out.get("copy_complete") or out.get("card_ejectable"):
        out["eta_s"] = 0.0
        return out
    done = float(out.get("bytes_done") or 0)
    total = float(out.get("bytes_total") or 0)
    rate = float(out.get("mb_s") or 0)
    eta: float | None = None
    if elapsed and elapsed > 0 and done > 0 and total > done:
        eta = (total - done) / done * elapsed
    elif rate > 0 and total > done:
        eta = (total - done) / (rate * 1024 * 1024)
    if eta is not None:
        out["eta_s"] = round(eta, 1)
    elif "eta_s" not in out:
        out["eta_s"] = None
    return out


def volume_free_bytes(path: Path) -> int:
    probe = path if path.exists() else path.parent
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def clip_rel(clip: ParsedClip) -> str:
    return f"{clip.mode}/{clip.camera}/{clip.name}"


def copy_file_counted(
    src: Path,
    dst: Path,
    *,
    chunk: int = COPY_CHUNK,
    on_progress: Callable[[int, int, float], None] | None = None,
) -> dict[str, Any]:
    if not src.is_file():
        raise FileNotFoundError(src)
    size = src.stat().st_size
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    done = 0
    t0 = time.perf_counter()
    last_cb = 0.0
    with src.open("rb") as inf, tmp.open("wb") as outf:
        while True:
            block = inf.read(chunk)
            if not block:
                break
            outf.write(block)
            done += len(block)
            elapsed = time.perf_counter() - t0
            if on_progress and elapsed - last_cb >= 0.5:
                on_progress(done, size, elapsed)
                last_cb = elapsed
        outf.flush()
        os.fsync(outf.fileno())
    tmp.replace(dst)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    wall = time.perf_counter() - t0
    if on_progress:
        on_progress(size, size, wall)
    return {
        "name": src.name,
        "bytes": size,
        "copy_s": round(wall, 3),
        "mb_s": mb_s(size, wall),
        "src": str(src),
        "dst": str(dst),
    }


def notify_card_ejectable(
    *,
    title: str = "AutoPilot",
    body: str = "Клипы скопированы. Карту можно извлечь и вернуть в регистратор.",
) -> None:
    if os.environ.get("AUTOPILOT_SKIP_NOTIFY") == "1":
        return
    script = (
        f"display notification {json.dumps(body)} with title {json.dumps(title)} "
        f'sound name "Glass"'
    )
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def slots_to_records(slots: list[Slot]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for s in slots:
        rows.append(
            {
                "index": s.index,
                "trip_index": s.trip_index,
                "start": s.start.isoformat(),
                "duration_s": s.duration_s,
                "front": s.front.name if s.front else None,
                "back": s.back.name if s.back else None,
            }
        )
    return rows


def records_to_slots(
    records: list[dict[str, Any]],
    files_by_name: dict[str, dict[str, Any]],
    resolve: Callable[[str], Path],
) -> list[Slot]:
    slots: list[Slot] = []
    for rec in records:
        front = _clip_from_record(files_by_name, rec.get("front"), resolve)
        back = _clip_from_record(files_by_name, rec.get("back"), resolve)
        slots.append(
            Slot(
                index=int(rec["index"]),
                trip_index=int(rec.get("trip_index") or 0),
                start=datetime.fromisoformat(str(rec["start"])),
                duration_s=float(rec["duration_s"]),
                front=front,
                back=back,
            )
        )
    return slots


def _clip_from_record(
    files_by_name: dict[str, dict[str, Any]],
    name: str | None,
    resolve: Callable[[str], Path],
) -> ParsedClip | None:
    if not name:
        return None
    meta = files_by_name.get(name) or {"name": name, "rel": name}
    path = resolve(name)
    parsed = parse_clip_path(path)
    if parsed is None:
        parsed = parse_clip_path(Path(str(meta.get("rel") or name)))
    if parsed is None:
        return None
    parsed.path = path
    dur = meta.get("duration_s")
    if dur is not None:
        parsed.duration_s = float(dur)
    return parsed


def remap_slots(slots: list[Slot], resolve: Callable[[str], Path]) -> list[Slot]:
    out: list[Slot] = []
    for s in slots:
        front = replace(s.front, path=resolve(s.front.name)) if s.front else None
        back = replace(s.back, path=resolve(s.back.name)) if s.back else None
        out.append(replace(s, front=front, back=back))
    return out


def input_source_for_slots(slots: list[Slot], spill: Path) -> str:
    spill_s = str(spill.resolve()) if spill.exists() else str(spill)
    for s in slots:
        for clip in (s.front, s.back):
            if clip and str(clip.path).startswith(spill_s):
                return "data"
    return "kingston"


def clips_from_slots(slots: list[Slot]) -> list[ParsedClip]:
    out: list[ParsedClip] = []
    seen: set[str] = set()
    for s in slots:
        for clip in (s.front, s.back):
            if clip and clip.name not in seen:
                seen.add(clip.name)
                out.append(clip)
    return out


def check_data_reserve(path: Path) -> None:
    free = volume_free_bytes(path)
    reserve = int(DATA_RESERVE_GIB * 1024**3)
    if free < reserve:
        raise RuntimeError(
            f"Need {DATA_RESERVE_GIB:.0f} GiB free on Data for harvest spill, "
            f"have {free / 1024**3:.1f} GiB"
        )


@dataclass
class HarvestIndex:
    schema: int = 1
    copy_complete: bool = False
    drain_complete: bool = False
    card_ejectable: bool = False
    notified: bool = False
    spill_dir: str = ""
    originals_dir: str = ""
    time_to_eject_s: float | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    slots_by_mode: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "copy_complete": self.copy_complete,
            "drain_complete": self.drain_complete,
            "card_ejectable": self.card_ejectable,
            "notified": self.notified,
            "spill_dir": self.spill_dir,
            "originals_dir": self.originals_dir,
            "time_to_eject_s": self.time_to_eject_s,
            "files": list(self.files),
            "slots_by_mode": self.slots_by_mode,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> HarvestIndex:
        return cls(
            schema=int(raw.get("schema") or 1),
            copy_complete=bool(raw.get("copy_complete")),
            drain_complete=bool(raw.get("drain_complete")),
            card_ejectable=bool(raw.get("card_ejectable")),
            notified=bool(raw.get("notified")),
            spill_dir=str(raw.get("spill_dir") or ""),
            originals_dir=str(raw.get("originals_dir") or ""),
            time_to_eject_s=raw.get("time_to_eject_s"),
            files=list(raw.get("files") or []),
            slots_by_mode=dict(raw.get("slots_by_mode") or {}),
        )


def load_harvest(pass_dir: Path) -> HarvestIndex | None:
    path = harvest_path(pass_dir)
    if not path.is_file():
        return None
    return HarvestIndex.from_dict(read_json(path))


class HarvestController:
    def __init__(
        self,
        pass_id: str,
        pass_dir: Path,
        *,
        on_progress: Callable[[], None] | None = None,
        on_event: Callable[[str], None] | None = None,
        notify: Callable[[], None] | None = notify_card_ejectable,
    ) -> None:
        self.pass_id = pass_id
        self.pass_dir = pass_dir
        self.spill = spill_dir(pass_id)
        self.originals = originals_dir(pass_dir)
        self.on_progress = on_progress
        self.on_event = on_event
        self._notify = notify
        self._lock = threading.Lock()
        self._in_use: set[str] = set()
        loaded = load_harvest(pass_dir)
        self.index = loaded or HarvestIndex(
            spill_dir=str(self.spill),
            originals_dir=str(self.originals),
        )
        if not self.index.spill_dir:
            self.index.spill_dir = str(self.spill)
        if not self.index.originals_dir:
            self.index.originals_dir = str(self.originals)
        self.live: dict[str, Any] = {
            "files_done": 0,
            "files_total": len(self.index.files),
            "bytes_done": 0,
            "bytes_total": 0,
            "paused": False,
            "pause_reason": None,
            "drain_files_done": 0,
            "drain_bytes_done": 0,
        }
        self._q: queue.Queue[str | None] = queue.Queue()
        self._drain_thread: threading.Thread | None = None
        self._drain_done = threading.Event()
        self._errors: list[BaseException] = []
        self._buf_bytes = 0
        self._copy_alive = False
        self._copy_t0: float | None = None

    def save(self) -> None:
        with self._lock:
            self.pass_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(harvest_path(self.pass_dir), self.index.to_dict())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            live = dict(self.live)
            idx = self.index.to_dict()
        live["pct"] = int(live.get("bytes_done", 0) / max(live.get("bytes_total") or 1, 1) * 99)
        if self.index.copy_complete:
            live["pct"] = 100 if self.index.drain_complete else min(99, live.get("pct") or 0)
        return enrich_harvest_eject({**idx, **live}, copy_t0=self._copy_t0)

    def files_by_name(self) -> dict[str, dict[str, Any]]:
        return {str(f["name"]): f for f in self.index.files if f.get("name")}

    def path_for(self, name: str, *, wait: bool = True, timeout_s: float = 3600) -> Path:
        meta = self.files_by_name().get(name)
        rel = str(meta["rel"]) if meta and meta.get("rel") else name
        deadline = time.monotonic() + timeout_s
        while True:
            spill_p = self.spill / rel
            orig_p = self.originals / rel
            if spill_p.is_file():
                return spill_p
            if orig_p.is_file():
                return orig_p
            if not wait:
                raise FileNotFoundError(name)
            if time.monotonic() > deadline:
                raise FileNotFoundError(f"harvest timeout: {name}")
            if self._errors:
                raise self._errors[0]
            time.sleep(0.2)

    def mark_in_use(self, names: list[str]) -> None:
        with self._lock:
            self._in_use.update(names)

    def unmark_in_use(self, names: list[str]) -> None:
        with self._lock:
            self._in_use.difference_update(names)

    def slots_for_mode(self, mode: str) -> list[Slot]:
        records = self.index.slots_by_mode.get(mode) or []
        return records_to_slots(records, self.files_by_name(), self.path_for)

    def remember_slots(self, slots_by_mode: dict[str, list[Slot]]) -> None:
        self.index.slots_by_mode = {
            mode: slots_to_records(slots) for mode, slots in slots_by_mode.items()
        }
        seen: dict[str, dict[str, Any]] = {}
        for slots in slots_by_mode.values():
            for clip in clips_from_slots(slots):
                seen[clip.name] = {
                    "name": clip.name,
                    "rel": clip_rel(clip),
                    "bytes": clip.path.stat().st_size if clip.path.is_file() else 0,
                    "duration_s": clip.duration_s,
                    "mode": clip.mode,
                    "camera": clip.camera,
                    "sd_path": str(clip.path),
                }
        self.index.files = list(seen.values())
        self.save()

    def ensure(self, clips: list[ParsedClip] | None = None) -> None:
        self.spill.mkdir(parents=True, exist_ok=True)
        self.originals.mkdir(parents=True, exist_ok=True)
        check_data_reserve(self.spill)
        if clips:
            by_name = {c.name: c for c in clips}
            if not self.index.files:
                self.index.files = [
                    {
                        "name": c.name,
                        "rel": clip_rel(c),
                        "bytes": c.path.stat().st_size if c.path.is_file() else 0,
                        "duration_s": c.duration_s,
                        "mode": c.mode,
                        "camera": c.camera,
                        "sd_path": str(c.path),
                    }
                    for c in clips
                ]
            else:
                for row in self.index.files:
                    src = by_name.get(str(row["name"]))
                    if src:
                        row["sd_path"] = str(src.path)
                        row["bytes"] = src.path.stat().st_size if src.path.is_file() else row.get("bytes") or 0
        self.live["files_total"] = len(self.index.files)
        self.live["bytes_total"] = sum(int(f.get("bytes") or 0) for f in self.index.files)
        self._start_drain()
        if not self.index.copy_complete:
            self._copy_from_sd()
        else:
            self._enqueue_remaining_drain()
            if self.index.card_ejectable and not self.index.notified:
                self._fire_eject()
        self._raise_drain()

    def wait_drain(self) -> None:
        self._enqueue_remaining_drain()
        if self._drain_thread:
            self._q.put(None)
            self._drain_thread.join()
        self._raise_drain()
        self.index.drain_complete = True
        self.save()
        if self.on_progress:
            self.on_progress()

    def cleanup_spill(self) -> None:
        if self.spill.is_dir():
            shutil.rmtree(self.spill, ignore_errors=True)

    def _fire_eject(self) -> None:
        self.index.card_ejectable = True
        if not self.index.notified:
            self.index.notified = True
            if self._notify:
                self._notify()
        self.save()
        if self.on_progress:
            self.on_progress()

    def _copy_from_sd(self) -> None:
        self._copy_alive = True
        reserve = int(DATA_RESERVE_GIB * 1024**3)
        t0 = time.perf_counter()
        self._copy_t0 = t0
        self.live["elapsed_s"] = 0.0
        copy_bytes = 0
        copy_files = 0
        pause_s = 0.0
        for row in self.index.files:
            self._raise_drain()
            rel = str(row["rel"])
            dest = self.spill / rel
            orig = self.originals / rel
            if dest.is_file() or orig.is_file():
                size = int(row.get("bytes") or (dest.stat().st_size if dest.is_file() else orig.stat().st_size))
                copy_bytes += size
                copy_files += 1
                if dest.is_file() and not orig.is_file():
                    self._q.put(rel)
                    with self._lock:
                        self._buf_bytes += size
                continue
            src = Path(str(row.get("sd_path") or ""))
            if not src.is_file():
                raise FileNotFoundError(f"SD clip missing: {row.get('name')} ({src})")
            while True:
                data_free = volume_free_bytes(self.spill)
                with self._lock:
                    why = pause_reason(self._buf_bytes, None, data_free, reserve)
                    if why is None:
                        self.live["paused"] = False
                        self.live["pause_reason"] = None
                        break
                    self.live["paused"] = True
                    self.live["pause_reason"] = why
                wait_t0 = time.perf_counter()
                time.sleep(0.5)
                pause_s += time.perf_counter() - wait_t0
                self.live["elapsed_s"] = round(time.perf_counter() - t0, 1)
                if self.on_progress:
                    self.on_progress()

            def on_prog(done: int, sz: int, elapsed: float, *, _row=row) -> None:
                self.live["bytes_done"] = copy_bytes + done
                self.live["files_done"] = copy_files
                wall = time.perf_counter() - t0
                self.live["elapsed_s"] = round(wall, 1)
                self.live["mb_s"] = mb_s(copy_bytes + done, wall)
                self.live["file"] = _row["name"]
                if self.on_progress:
                    self.on_progress()

            rec = copy_file_counted(src, dest, on_progress=on_prog)
            copy_bytes += rec["bytes"]
            copy_files += 1
            with self._lock:
                self._buf_bytes += rec["bytes"]
            self.live["bytes_done"] = copy_bytes
            self.live["files_done"] = copy_files
            # Drain to Kingston only when Data is under reserve pressure.
            # Otherwise encode reads spill without competing for Kingston writes.
            data_free = volume_free_bytes(self.spill)
            if pause_reason(self._buf_bytes, None, data_free, reserve):
                self._q.put(rel)
            self.save()
            if self.on_progress:
                self.on_progress()
            if self.on_event and (copy_files % 10 == 0 or copy_files == len(self.index.files)):
                self.on_event(
                    f"harvest copy {copy_files}/{len(self.index.files)} "
                    f"{mb_s(copy_bytes, time.perf_counter() - t0)} MB/s"
                )
        self._copy_alive = False
        self.index.copy_complete = True
        self.index.time_to_eject_s = round(time.perf_counter() - t0, 3)
        self.live["pause_s"] = round(pause_s, 3)
        self.live["elapsed_s"] = self.index.time_to_eject_s
        self.live["eta_s"] = 0.0
        self._fire_eject()

    def _enqueue_remaining_drain(self) -> None:
        for row in self.index.files:
            rel = str(row["rel"])
            if (self.spill / rel).is_file() and not (self.originals / rel).is_file():
                self._q.put(rel)

    def _start_drain(self) -> None:
        if self.index.drain_complete:
            self._drain_done.set()
            return
        if self._drain_thread and self._drain_thread.is_alive():
            return
        self._drain_done.clear()
        self._drain_thread = threading.Thread(target=self._drain_loop, name="autopilot-drain", daemon=True)
        self._drain_thread.start()

    def _drain_loop(self) -> None:
        drain_bytes = 0
        drain_files = 0
        reserve = int(DATA_RESERVE_GIB * 1024**3)
        try:
            while True:
                rel = self._q.get()
                if rel is None:
                    break
                src = self.spill / rel
                dst = self.originals / rel
                if not src.is_file():
                    if dst.is_file():
                        drain_files += 1
                        self.live["drain_files_done"] = drain_files
                    continue
                rec = copy_file_counted(src, dst)
                drain_bytes += rec["bytes"]
                drain_files += 1
                self.live["drain_bytes_done"] = drain_bytes
                self.live["drain_files_done"] = drain_files
                name = src.name
                with self._lock:
                    self._buf_bytes = max(0, self._buf_bytes - rec["bytes"])
                    in_use = name in self._in_use
                data_free = volume_free_bytes(self.spill)
                pressure = pause_reason(self._buf_bytes, None, data_free, reserve)
                if pressure and not in_use:
                    src.unlink(missing_ok=True)
                if self.on_progress:
                    self.on_progress()
        except BaseException as exc:  # noqa: BLE001
            self._errors.append(exc)
        finally:
            self._drain_done.set()

    def _raise_drain(self) -> None:
        if self._errors:
            raise self._errors[0]
