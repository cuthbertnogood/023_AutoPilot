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