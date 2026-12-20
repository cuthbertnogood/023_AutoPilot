"""Publish-time reconcile for iCloud offload status.json (phase vs live volume cards)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

REQUIRED_VOLUME_NAMES: tuple[str, ...] = ("K-DATA", "K-DATA-2")

_STALE_UNMOUNT = re.compile(r"не осталось смонтированных", re.I)
_STALE_RO = re.compile(r"read-only", re.I)


@dataclass(frozen=True)
class ThreadHints:
    scan_alive: bool = False
    wait_ssd_alive: bool = False
    copy_alive: bool = False


def mounted_required_names(volumes: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for name in REQUIRED_VOLUME_NAMES:
        card = volumes.get(name) or {}
        if card.get("mounted"):
            out.append(name)
    return out


def all_required_mounted(volumes: dict[str, Any]) -> bool:
    return len(mounted_required_names(volumes)) == len(REQUIRED_VOLUME_NAMES)


def _stale_connect_message(message: str) -> bool:
    lowered = (message or "").lower()
    return "подключите" in lowered or "жду подключения" in lowered


def _scan_busy(scan: dict[str, Any]) -> bool:
    if scan.get("live"):
        return True
    if scan.get("files_total"):
        return True
    return bool(scan.get("volumes"))


def reconcile_offload_snapshot(
    snapshot: dict[str, Any],
    *,
    hints: ThreadHints | None = None,
) -> dict[str, Any]:
    """Return a copy of snapshot with phase/message aligned to volumes and threads."""
    out = dict(snapshot)
    hints = hints or ThreadHints()
    raw_phase = str(snapshot.get("phase") or "idle")
    phase = raw_phase
    message = str(snapshot.get("message") or "")
    volumes = snapshot.get("volumes") or {}
    if not isinstance(volumes, dict):
        volumes = {}
    scan = snapshot.get("scan") or {}
    if not isinstance(scan, dict):
        scan = {}
    ready = bool(snapshot.get("ready_for_copy"))
    paused = bool(snapshot.get("paused"))
    reconciled = False

    if phase == "waiting_ssd":
        if hints.scan_alive or _scan_busy(scan):
            phase = "scanning"
            message = (
                "сканирование томов"
                if _scan_busy(scan)
                else "подготовка томов перед сканированием"
            )
            reconciled = True
        elif all_required_mounted(volumes) and hints.wait_ssd_alive:
            phase = "scanning"
            message = "подготовка томов (read-only)…"
            reconciled = True
        elif all_required_mounted(volumes) and ready:
            phase = "idle"
            message = "готово к копированию"
            reconciled = True
        elif all_required_mounted(volumes) and _stale_connect_message(message):
            phase = "idle"
            message = (
                "тома K-DATA и K-DATA-2 на месте — жду сканирования или нажмите «Пересканировать»"
            )
            reconciled = True

    mounted = mounted_required_names(volumes)
    if phase == "error" and mounted:
        if _STALE_UNMOUNT.search(message):
            phase = "paused" if paused else "idle"
            message = (
                "Тома снова смонтированы. Остановка была из-за краткого пропадания диска."
            )
            reconciled = True
        elif _STALE_RO.search(message):
            all_ro = all(
                (volumes.get(name) or {}).get("read_only") is True for name in mounted
            )
            if all_ro:
                phase = "paused" if paused else "idle"
                message = "Тома уже только для чтения. Ошибка перемонтирования устарела."
                reconciled = True

    out["phase"] = phase
    out["message"] = message
    if reconciled:
        out["phase_raw"] = raw_phase
        out["status_reconciled"] = True
    return out


def prefer_fresh_icloud_link(
    memory: dict[str, Any], loaded: dict[str, Any] | None
) -> dict[str, Any]:
    """File snapshot wins when this process's memory is empty or older."""
    if not isinstance(loaded, dict) or "ok" not in loaded:
        return memory
    if memory.get("ok") is None:
        return loaded
    mem_at = str(memory.get("checked_at") or "")
    file_at = str(loaded.get("checked_at") or "")
    if file_at > mem_at:
        return loaded
    return memory


def overlay_live_backup_queue(
    forecast: dict[str, Any],
    *,
    queue_files: int,
    queue_bytes: int,
    upload_rate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Walk of BACKUP is the local queue; plan remain=0 must not hide it."""
    fc = dict(forecast)
    files = max(0, int(queue_files or 0))
    nbytes = max(0, int(queue_bytes or 0))
    fc["local_queue"] = {"files": files, "bytes": nbytes}
    up = dict(fc.get("upload") or {})
    plan_remain = max(0, int(up.get("remain_bytes") or 0))
    remain = max(plan_remain, nbytes)
    up["remain_bytes"] = remain
    rate = upload_rate if isinstance(upload_rate, dict) else {}
    bps = rate.get("bps")
    try:
        bps_f = float(bps) if bps is not None else 0.0
    except (TypeError, ValueError):
        bps_f = 0.0
    if bps_f > 0:
        up["bps"] = bps_f
    else:
        try:
            bps_f = float(up["bps"]) if up.get("bps") is not None else 0.0
        except (TypeError, ValueError):
            bps_f = 0.0
    if remain <= 0:
        up["eta_s"] = 0.0
    elif bps_f > 0:
        up["eta_s"] = round(remain / bps_f, 1)
    else:
        up["eta_s"] = None
    fc["upload"] = up
    wall = dict(fc.get("wall") or {})
    if remain > 0:
        eta = up.get("eta_s")
        wall_eta = wall.get("eta_s")
        if eta is None:
            if wall_eta == 0.0:
                wall["eta_s"] = None
        elif wall_eta is None or wall_eta == 0.0 or (
            isinstance(wall_eta, (int, float)) and eta > float(wall_eta)
        ):
            wall["eta_s"] = eta
    fc["wall"] = wall
    return fc


def overlay_icloud_link_queue(
    icloud: dict[str, Any],
    *,
    queue_files: int,
    queue_bytes: int,
) -> dict[str, Any]:
    """Link snapshot keeps quota/ok; queue always comes from the BACKUP walk."""
    out = dict(icloud or {})
    out["queue_files"] = max(0, int(queue_files or 0))
    out["queue_bytes"] = max(0, int(queue_bytes or 0))
    return out