#!/usr/bin/env python3
"""Host CPU / RAM / disk sampling for bench phases (macOS, no psutil)."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

CPU_RE = re.compile(
    r"CPU usage:\s+([\d.]+)% user,\s+([\d.]+)% sys,\s+([\d.]+)% idle",
    re.I,
)
IOSTAT_ROW = re.compile(r"^\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)")
IOSTAT_ROW2 = re.compile(
    r"^\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)"
)


def iostat_disk_for_path(path: Path) -> str:
    try:
        out = subprocess.check_output(["df", str(path)], text=True, stderr=subprocess.DEVNULL)
        dev = out.strip().splitlines()[-1].split()[0]
        m = re.match(r"/dev/(disk\d+)", dev)
        if m:
            return m.group(1)
    except (subprocess.CalledProcessError, IndexError, OSError):
        pass
    return "disk0"


_MONITOR_DISK_CACHE: dict[str, str] = {}


def _iostat_disk_recordable(disk: str) -> bool:
    try:
        subprocess.run(
            ["iostat", "-d", disk, "1", "1"],
            check=True,
            capture_output=True,
            text=True,
            timeout=6,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False


def resolve_monitor_disk(disk: str) -> str:
    """APFS volumes (e.g. disk3) often fail iostat -d; use disk0/disk4 instead."""
    if disk in _MONITOR_DISK_CACHE:
        return _MONITOR_DISK_CACHE[disk]
    if _iostat_disk_recordable(disk):
        _MONITOR_DISK_CACHE[disk] = disk
        return disk
    for fallback in ("disk0", "disk4"):
        if fallback != disk and _iostat_disk_recordable(fallback):
            _MONITOR_DISK_CACHE[disk] = fallback
            return fallback
    _MONITOR_DISK_CACHE[disk] = disk
    return disk


def _cpu_busy_pct() -> float:
    try:
        out = subprocess.check_output(
            ["top", "-l", "1", "-n", "0"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        m = CPU_RE.search(out)
        if m:
            user, sys_, _idle = map(float, m.groups())
            return user + sys_
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        pass
    return 0.0


def _mem_stats() -> dict[str, float]:
    page = 16384
    try:
        page = int(subprocess.check_output(["sysctl", "-n", "hw.pagesize"], text=True).strip())
        total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
    except (ValueError, subprocess.CalledProcessError):
        total = 16 * 1024**3

    free_p = active_p = inactive_p = wired_p = compressed_p = 0
    try:
        for line in subprocess.check_output(["vm_stat"], text=True).splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            val = val.strip().rstrip(".")
            if not val.isdigit():
                continue
            n = int(val)
            k = key.strip()
            if k == "Pages free":
                free_p = n
            elif k == "Pages active":
                active_p = n
            elif k == "Pages inactive":
                inactive_p = n
            elif k == "Pages wired down":
                wired_p = n
            elif k == "Pages occupied by compressor":
                compressed_p = n
    except (subprocess.CalledProcessError, OSError):
        pass

    used_pages = active_p + wired_p + compressed_p
    used_bytes = used_pages * page
    used_pct = (used_bytes / total) * 100 if total else 0.0
    return {
        "mem_used_gb": used_bytes / 1e9,
        "mem_used_pct": used_pct,
        "mem_compressed_gb": (compressed_p * page) / 1e9,
    }


def _parse_dual_iostat_mb_s(out: str) -> tuple[float, float] | None:
    last: tuple[float, float] | None = None
    for line in out.splitlines():
        m = IOSTAT_ROW2.match(line)
        if m:
            last = (float(m.group(3)), float(m.group(6)))
    return last


def _parse_iostat_mb_s_n(out: str, n: int) -> tuple[float, ...] | None:
    last: tuple[float, ...] | None = None
    need = n * 3
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != need:
            continue
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            continue
        last = tuple(nums[i * 3 + 2] for i in range(n))
    return last


def _multi_disk_mb_s(disks: list[str]) -> list[float]:
    resolved = [resolve_monitor_disk(d) for d in disks]
    unique: list[str] = list(dict.fromkeys(resolved))
    if len(unique) == 1:
        mb = _disk_mb_s(unique[0])
        return [mb] * len(disks)
    try:
        out = subprocess.check_output(
            ["iostat", "-d", *unique, "1", "2"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=8 + 4 * len(unique),
        )
        parsed = _parse_iostat_mb_s_n(out, len(unique))
        if parsed:
            by_disk = dict(zip(unique, parsed))
            return [by_disk[r] for r in resolved]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        pass
    return [_disk_mb_s(r) for r in resolved]


def _dual_disk_mb_s(disk_a: str, disk_b: str) -> tuple[float, float]:
    """MB/s for disk_a and disk_b (iostat order: first arg → col 3, second → col 6)."""
    a, b = _multi_disk_mb_s([disk_a, disk_b])
    return a, b


def _disk_mb_s(disk: str) -> float:
    """One-second iostat sample (blocks ~2s)."""
    try:
        out = subprocess.check_output(
            ["iostat", "-d", disk, "1", "2"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
        last_mb: float | None = None
        for line in out.splitlines():
            m = IOSTAT_ROW.match(line)
            if m:
                last_mb = float(m.group(3))
        return last_mb if last_mb is not None else 0.0
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return 0.0


def _volume_space(path: Path) -> tuple[float, float, float]:
    """Return (used_pct, free_gb, total_gb) for the volume of path."""
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total <= 0:
            return 0.0, 0.0, 0.0
        used_pct = ((total - free) / total) * 100
        return used_pct, free / (1024**3), total / (1024**3)
    except OSError:
        return 0.0, 0.0, 0.0


def _volume_used_pct(path: Path) -> float:
    return _volume_space(path)[0]


SERIES_KEYS = (
    "cpu_busy_pct",
    "mem_used_gb",
    "mem_used_pct",
    "mem_compressed_gb",
    "disk_mb_s",
    "sd_mb_s",
    "ssd_mb_s",
    "data_mb_s",
    "kingston_mb_s",
    "volume_used_pct",
    "volume_free_gb",
    "volume_total_gb",
)


def samples_to_series(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not samples:
        return []
    t0 = float(samples[0]["t"])
    out: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"t_s": round(float(s["t"]) - t0, 2)}
        for k in SERIES_KEYS:
            if k in s:
                row[k] = s[k]
        out.append(row)
    return out


def write_phase_svg(phase: str, series: list[dict[str, Any]], path: Path) -> None:
    """Stacked mini charts (CPU, RAM, disk) as standalone SVG."""
    if len(series) < 2:
        return
    tracks: list[tuple[str, str, str, float, float]] = []
    if any("cpu_busy_pct" in p for p in series):
        tracks.append(("cpu_busy_pct", "CPU %", "#f5b041", 0.0, 100.0))
    if any("mem_used_gb" in p for p in series):
        mx = max(float(p["mem_used_gb"]) for p in series if "mem_used_gb" in p)
        tracks.append(("mem_used_gb", "RAM GB", "#5dade2", 0.0, max(mx * 1.1, 1.0)))
    if any("sd_mb_s" in p for p in series):
        mx = max(float(p["sd_mb_s"]) for p in series if "sd_mb_s" in p)
        tracks.append(("sd_mb_s", "SD read MB/s", "#58d68d", 0.0, max(mx * 1.1, 1.0)))
    if any("data_mb_s" in p for p in series):
        mx = max(float(p["data_mb_s"]) for p in series if "data_mb_s" in p)
        tracks.append(("data_mb_s", "Data MB/s", "#af7ac5", 0.0, max(mx * 1.1, 1.0)))
    if any("kingston_mb_s" in p for p in series):
        mx = max(float(p["kingston_mb_s"]) for p in series if "kingston_mb_s" in p)
        tracks.append(("kingston_mb_s", "Kingston MB/s", "#48c9b0", 0.0, max(mx * 1.1, 1.0)))
    elif any("ssd_mb_s" in p for p in series):
        mx = max(float(p["ssd_mb_s"]) for p in series if "ssd_mb_s" in p)
        tracks.append(("ssd_mb_s", "SSD write MB/s", "#48c9b0", 0.0, max(mx * 1.1, 1.0)))
    if not any(
        k in p for p in series for k in ("sd_mb_s", "ssd_mb_s", "data_mb_s", "kingston_mb_s")
    ) and any("disk_mb_s" in p for p in series):
        mx = max(float(p["disk_mb_s"]) for p in series if "disk_mb_s" in p)
        tracks.append(("disk_mb_s", "Disk MB/s", "#58d68d", 0.0, max(mx * 1.1, 1.0)))
    if not tracks:
        return

    t_end = max(float(p["t_s"]) for p in series)
    pad_l, pad_r, pad_t, pad_b = 48, 12, 28, 8
    row_h, gap = 72, 10
    w = 820
    h = pad_t + len(tracks) * (row_h + gap) + pad_b
    plot_w = w - pad_l - pad_r

    def y_pos(val: float, lo: float, hi: float, y0: int) -> float:
        if hi <= lo:
            return y0 + row_h / 2
        r = (val - lo) / (hi - lo)
        return y0 + row_h - r * row_h

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}" style="background:#0f1419;font-family:system-ui,sans-serif">',
        f'<text x="{pad_l}" y="18" fill="#8b9bb4" font-size="13">{phase} · host load</text>',
    ]
    for i, (key, label, color, lo, hi) in enumerate(tracks):
        y0 = pad_t + i * (row_h + gap)
        parts.append(f'<text x="4" y="{y0 + row_h / 2 + 4}" fill="#8b9bb4" font-size="11">{label}</text>')
        parts.append(
            f'<rect x="{pad_l}" y="{y0}" width="{plot_w}" height="{row_h}" '
            f'fill="#1a2332" rx="4"/>'
        )
        pts: list[str] = []
        for p in series:
            if key not in p or t_end <= 0:
                continue
            x = pad_l + (float(p["t_s"]) / t_end) * plot_w
            y = y_pos(float(p[key]), lo, hi, y0)
            pts.append(f"{x:.1f},{y:.1f}")
        if len(pts) >= 2:
            parts.append(
                f'<polyline fill="none" stroke="{color}" stroke-width="1.5" '
                f'points="{" ".join(pts)}"/>'
            )
    parts.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {"samples": 0}

    def col(key: str) -> dict[str, float]:
        vals = [float(s[key]) for s in samples if key in s]
        if not vals:
            return {}
        return {
            "avg": round(sum(vals) / len(vals), 2),
            "max": round(max(vals), 2),
            "min": round(min(vals), 2),
        }

    return {
        "samples": len(samples),
        "cpu_busy_pct": col("cpu_busy_pct"),
        "mem_used_gb": col("mem_used_gb"),
        "mem_used_pct": col("mem_used_pct"),
        "mem_compressed_gb": col("mem_compressed_gb"),
        "disk_mb_s": col("disk_mb_s"),
        "sd_mb_s": col("sd_mb_s"),
        "ssd_mb_s": col("ssd_mb_s"),
        "data_mb_s": col("data_mb_s"),
        "kingston_mb_s": col("kingston_mb_s"),
        "volume_used_pct": col("volume_used_pct"),
        "volume_free_gb": col("volume_free_gb"),
        "volume_total_gb": col("volume_total_gb"),
    }


class HostMonitor:
    """Background sampler; disk iostat ~every 2s, CPU/RAM every tick."""

    def __init__(
        self,
        *,
        watch_path: Path,
        disk: str | None = None,
        disk_secondary: str | None = None,
        disk_tertiary: str | None = None,
        interval: float = 1.0,
        paused_check: Callable[[], bool] | None = None,
    ):
        self.watch_path = watch_path
        self.disk = disk or iostat_disk_for_path(watch_path)
        self.disk_secondary = disk_secondary
        self.disk_tertiary = disk_tertiary
        self.interval = interval
        self.paused_check = paused_check
        self.samples: list[dict[str, Any]] = []
        self.current: dict[str, Any] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._disk_thread: threading.Thread | None = None
        self._last_disk_mb_s = 0.0
        self._last_disk_secondary_mb_s = 0.0
        self._last_disk_tertiary_mb_s = 0.0
        self._disk_lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._disk_thread = threading.Thread(target=self._disk_loop, daemon=True)
        self._thread.start()
        self._disk_thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        if self._disk_thread:
            self._disk_thread.join(timeout=10)
        series = samples_to_series(self.samples)
        summary = summarize(self.samples)
        summary["disk"] = self.disk
        summary["disk_iostat"] = resolve_monitor_disk(self.disk)
        if self.disk_secondary:
            summary["disk_secondary"] = self.disk_secondary
            summary["disk_secondary_iostat"] = resolve_monitor_disk(self.disk_secondary)
        if self.disk_tertiary:
            summary["disk_tertiary"] = self.disk_tertiary
            summary["disk_tertiary_iostat"] = resolve_monitor_disk(self.disk_tertiary)
        summary["watch_path"] = str(self.watch_path)
        summary["series"] = series
        summary["duration_s"] = round(series[-1]["t_s"], 2) if series else 0.0
        return summary

    def _disk_loop(self) -> None:
        while not self._stop.is_set():
            if self.paused_check and self.paused_check():
                if self._stop.wait(0.5):
                    break
                continue
            if self.disk_tertiary and self.disk_secondary:
                a, b, c = _multi_disk_mb_s(
                    [self.disk, self.disk_secondary, self.disk_tertiary]
                )
                with self._disk_lock:
                    self._last_disk_mb_s = a
                    self._last_disk_secondary_mb_s = b
                    self._last_disk_tertiary_mb_s = c
            elif self.disk_secondary:
                a, b = _dual_disk_mb_s(self.disk, self.disk_secondary)
                with self._disk_lock:
                    self._last_disk_mb_s = a
                    self._last_disk_secondary_mb_s = b
            else:
                mb = _disk_mb_s(resolve_monitor_disk(self.disk))
                with self._disk_lock:
                    self._last_disk_mb_s = mb
            if self._stop.wait(2.0):
                break

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.paused_check and self.paused_check():
                if self._stop.wait(self.interval):
                    break
                continue
            mem = _mem_stats()
            with self._disk_lock:
                disk_mb = self._last_disk_mb_s
                disk_b = self._last_disk_secondary_mb_s
                disk_c = self._last_disk_tertiary_mb_s
            used_pct, free_gb, total_gb = _volume_space(self.watch_path)
            snap = {
                "t": time.time(),
                "cpu_busy_pct": round(_cpu_busy_pct(), 2),
                "disk_mb_s": round(disk_mb, 2),
                "volume_used_pct": round(used_pct, 2),
                "volume_free_gb": round(free_gb, 2),
                "volume_total_gb": round(total_gb, 2),
                **{k: round(v, 3) for k, v in mem.items()},
            }
            if self.disk_tertiary and self.disk_secondary:
                snap["sd_mb_s"] = round(disk_mb, 2)
                snap["data_mb_s"] = round(disk_b, 2)
                snap["kingston_mb_s"] = round(disk_c, 2)
                snap["ssd_mb_s"] = round(disk_c, 2)
            elif self.disk_secondary:
                snap["sd_mb_s"] = round(disk_mb, 2)
                snap["ssd_mb_s"] = round(disk_b, 2)
            self.samples.append(snap)
            self.current = snap
            if self._stop.wait(self.interval):
                break