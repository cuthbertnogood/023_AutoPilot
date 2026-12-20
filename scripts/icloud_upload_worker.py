#!/usr/bin/env python3
"""Пайплайн заливки: BACKUP_V2 → iCloud → освобождение диска; Яндекс — якорь сбоя.

Основной путь — guaranteed в iCloud. После подтверждённого сбоя файла (при живой
связи) — зеркало сбоев в локальную папку Яндекса ``~/Yandex.Disk.localized/BACKUP/k-data``.
Совпадение размера там — облачный якорь: bird больше не получает этот файл, лишние
копии с Mac (BACKUP_V2, полка, карантин) снимаются. Бэклог зеркала: старт, после пачки
и пока есть очередь без источника (повтор, когда байты снова на Mac). Нет связи с
iCloud — ждём, очередь в Яндекс пачкой не сбрасываем. Отключить зеркало:
``ICLOUD_OFFLOAD_YANDEX_MIRROR=0``.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_status import overlay_live_backup_queue  # noqa: E402
from icloud_offload_work import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    DEFAULT_STATE_DIR,
    bird_upload_view,
    backup_local_queue_snapshot,
    build_destination_summary,
    build_forecast,
    QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES,
    collect_material_upload_paths,
    copy_job_active,
    demote_false_guaranteed,
    promote_evicted_junk_copied,
    promote_settled_copied,
    promote_yandex_anchored,
    dirty_stale_packages,
    disk_free_bytes,
    drop_sync_junk,
    entry_for_backup_path,
    move_failed_upload_to_shelf,
    ensure_bird_stall_watch,
    entry_from_key,
    evict_paths,
    heal_locals_via_offload_batch,
    trim_large_backup_inflight,
    migrate_quarantine_to_cache,
    migrate_upload_shelf_to_cache,
    QUARANTINE_LOCAL_DIR,
    icloud_link_snapshot,
    icloud_reachable,
    load_manifest,
    load_status_file,
    promote_manifest_stage,
    queue_upload_rate,
    quarantine_has_pending,
    restore_quarantine_locals_to_backup,
    transfer_rate,
    run_yandex_mirror_for_failed_uploads,
    upload_still_local,
    utc_now,
    wait_upload,
    yandex_mirror_enabled,
    yandex_route_totals,
)
from icloud_upload_lifecycle import (  # noqa: E402
    read_upload_control,
    upload_worker_alive,
    write_upload_control,
)
from json_utf8 import dumps as json_dumps, utf8_text  # noqa: E402
from uploader import find_conflicts, resolve_all_conflicts  # noqa: E402

UPLOAD_POLL_SEC = 5.0
YANDEX_BACKLOG_RETRY_SEC = 60.0
CONFLICT_SCAN_INTERVAL_SEC = 300.0
DATALESS_ACTIVE = frozenset({"waiting_upload", "evicting"})


class UploadWorker:
    def __init__(self, state_dir: Path, backup_root: Path) -> None:
        self.state_dir = state_dir.resolve()
        self.backup_root = backup_root.resolve()
        self.manifest_path = self.state_dir / "manifest.jsonl"
        self.copy_status_path = self.state_dir / "status.json"
        self.status_path = self.state_dir / "upload_status.json"
        self._log_path = self.state_dir / "icloud_upload.log"
        self._lock = threading.RLock()
        self._phase = "idle"
        self._message = ""
        self._activity = ""
        self._current_file = ""
        self._log: list[str] = []
        self._last_flush = 0.0
        self._plan_dataless_bytes = 0
        self._dataless_rate_origin: int | None = None
        self._dataless_rate_active_s = 0.0
        self._dataless_rate_segment_start: float | None = None
        self._dataless_rate_open = False
        self._bytes_total = 0
        self._cached_paths: list[Path] | None = None
        self._last_conflict_scan = 0.0
        self._last_manifest_heal_at = 0.0
        self._last_yandex_backlog_at = 0.0

    def log(self, msg: str) -> None:
        line = f"{datetime_now()} {utf8_text(msg)}"
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as lf:
                lf.write(line + "\n")
        except OSError:
            pass
        with self._lock:
            self._log.append(line)
            if len(self._log) > 200:
                self._log = self._log[-200:]

    def set_phase(self, phase: str, message: str = "") -> None:
        with self._lock:
            self._phase = phase
            self._message = message
            self._sync_dataless_clock()
        self.flush_status(force=True)

    def _sync_dataless_clock(self) -> None:
        now = time.monotonic()
        active = self._phase in DATALESS_ACTIVE and not read_upload_control(
            self.state_dir
        ).get("paused")
        if active and not self._dataless_rate_open:
            if self._dataless_rate_origin is None:
                self._dataless_rate_origin = self._plan_dataless_bytes
            self._dataless_rate_segment_start = now
            self._dataless_rate_open = True
        elif not active and self._dataless_rate_open:
            if self._dataless_rate_segment_start is not None:
                self._dataless_rate_active_s += max(
                    0.0, now - self._dataless_rate_segment_start
                )
            self._dataless_rate_segment_start = None
            self._dataless_rate_open = False

    def _dataless_rate_view(self) -> dict[str, Any]:
        elapsed = self._dataless_rate_active_s
        if self._dataless_rate_open and self._dataless_rate_segment_start is not None:
            elapsed += max(0.0, time.monotonic() - self._dataless_rate_segment_start)
        return transfer_rate(
            self._dataless_rate_origin,
            self._plan_dataless_bytes,
            self._bytes_total,
            elapsed,
        )

    def _refresh_plan_meters(self, manifest: dict[str, Any], paths: list[Path]) -> None:
        copy_st = load_status_file(self.copy_status_path)
        pr = copy_st.get("progress") or {}
        total = int(pr.get("bytes_total") or 0)
        if total <= 0:
            total = sum(int(manifest.get(k, {}).get("size") or 0) for k in manifest)
        dataless = 0
        for key, row in manifest.items():
            if str(row.get("stage") or "") == "guaranteed":
                dataless += int(row.get("size") or 0)
        with self._lock:
            self._bytes_total = total
            self._plan_dataless_bytes = dataless
            if self._dataless_rate_origin is None:
                self._dataless_rate_origin = dataless
        _ = paths

    def _build_status(self, *, queue_files: int, queue_bytes: int) -> dict[str, Any]:
        with self._lock:
            self._sync_dataless_clock()
            upload_rate = self._dataless_rate_view()
            bytes_total = self._bytes_total
            dataless = self._plan_dataless_bytes
        copy_st = load_status_file(self.copy_status_path)
        copy_active = copy_job_active(copy_st)
        destination = build_destination_summary(
            state_dir=self.state_dir,
            bytes_total=bytes_total,
            dataless_bytes=dataless,
        )
        y_reserved = int((destination.get("yandex") or {}).get("total_bytes") or 0)
        live_rate = queue_upload_rate(queue_bytes)
        fc = overlay_live_backup_queue(
            build_forecast(
                bytes_total=bytes_total,
                bytes_done=int((copy_st.get("progress") or {}).get("bytes_done") or 0),
                dataless_bytes=dataless,
                partial_progress=0,
                queue_files=queue_files,
                copy_rate=dict((copy_st.get("rate") or {})),
                upload_rate=upload_rate,
                yandex_reserved_bytes=y_reserved,
            ),
            queue_files=queue_files,
            queue_bytes=queue_bytes,
            upload_rate=live_rate,
        )
        ctrl = read_upload_control(self.state_dir)
        # Avoid lsof on every flush (walk queue + idle timer are enough for UI).
        bird = dict(bird_upload_view(probe_busy=False))
        bird["queue_files"] = queue_files
        bird["queue_bytes"] = queue_bytes
        if fc["upload"].get("bps") is not None:
            bird["bps"] = fc["upload"]["bps"]
            bird["eta_s"] = fc["upload"]["eta_s"]
        icloud = dict(icloud_link_snapshot())
        icloud["queue_files"] = queue_files
        icloud["queue_bytes"] = queue_bytes
        return {
            "phase": self._phase,
            "message": self._message,
            "activity": self._activity,
            "paused": bool(ctrl.get("paused")),
            "copy_job_active": copy_active,
            "progress": {
                "queue_files": queue_files,
                "queue_bytes": queue_bytes,
                "bytes_total": bytes_total,
                "dataless_bytes": dataless,
            },
            "forecast": fc,
            "destination": destination,
            "upload": bird,
            "icloud": icloud,
            "disk_free_bytes": disk_free_bytes(Path("/")),
            "current_file": self._current_file,
            "backup_root": str(self.backup_root),
            "pid": os.getpid(),
            "log": list(self._log[-80:]),
            "updated_at": utc_now(),
        }

    def flush_status(
        self, *, force: bool = True, min_interval: float = 0.75, paths: list[Path] | None = None
    ) -> None:
        now = time.time()
        if not force and now - self._last_flush < min_interval:
            return
        if paths is not None:
            self._cached_paths = paths
        elif self._cached_paths is not None:
            paths = self._cached_paths
        else:
            manifest = load_manifest(self.manifest_path)
            paths = collect_material_upload_paths(self.backup_root, manifest)
            self._cached_paths = paths
        walk_q = backup_local_queue_snapshot(self.backup_root)
        self._last_flush = now
        data = self._build_status(
            queue_files=int(walk_q.get("files") or 0),
            queue_bytes=int(walk_q.get("bytes") or 0),
        )
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json_dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.status_path)
        copy_raw = load_status_file(self.copy_status_path)
        from icloud_status_publish import build_publish_snapshot  # noqa: PLC0415
        from icloud_status_publish import get_status_publisher  # noqa: PLC0415

        get_status_publisher().offer(build_publish_snapshot(copy_raw, data))

    def _pause_check(self) -> bool:
        return bool(read_upload_control(self.state_dir).get("paused"))

    def _stop_check(self) -> bool:
        return bool(read_upload_control(self.state_dir).get("stop"))

    def _on_cloud_link(self, up: bool, detail: str) -> None:
        if up:
            self.log("связь с iCloud восстановлена, продолжаю заливку")
            self.set_phase("waiting_upload", "заливка iCloud возобновлена")
            return
        self.log(f"связь с iCloud прервана: {detail}")
        self.set_phase("reconnecting", "нет связи с iCloud, жду восстановления")

    def note_activity(self, info: dict[str, Any]) -> None:
        op = str(info.get("op") or "работаю")
        file = str(info.get("file") or "")
        name = file.rsplit("/", 1)[-1] if file else ""
        with self._lock:
            self._activity = f"{op}: {name}" if name else op
            if file:
                self._current_file = file
        self.flush_status(force=False)

    def _entry_for_path(self, path: Path, manifest: dict[str, Any]) -> Any:
        try:
            rel = path.relative_to(self.backup_root)
        except ValueError:
            return None
        if len(rel.parts) < 2:
            return None
        key = f"{rel.parts[0]}:{Path(*rel.parts[1:]).as_posix()}"
        row = manifest.get(key) or {}
        try:
            size = int(row.get("size") or path.stat().st_size)
        except OSError:
            size = int(row.get("size") or 0)
        if size <= 0:
            return None
        return entry_from_key(key, size)

    def _initial_reclaim(self) -> None:
        quarantine_migrated = migrate_quarantine_to_cache()
        if quarantine_migrated:
            self.log(f"карантин перенёс в кэш: {quarantine_migrated} элементов")
        shelf_migrated = migrate_upload_shelf_to_cache()
        if shelf_migrated:
            self.log(f"полку заливки перенёс в кэш: {shelf_migrated} элементов")
        manifest = load_manifest(self.manifest_path)
        demoted = demote_false_guaranteed(
            self.backup_root, self.manifest_path, manifest
        )
        if demoted:
            self.log(f"manifest: снял ложный guaranteed (ещё локально): {demoted}")
        yandex_up = promote_yandex_anchored(
            self.state_dir, self.backup_root, self.manifest_path, manifest
        )
        if yandex_up:
            self.log(f"manifest: якорь Яндекса → guaranteed: {yandex_up}")
        junk_up = promote_evicted_junk_copied(
            self.backup_root, self.manifest_path, manifest
        )
        if junk_up:
            self.log(f"manifest: evicted junk → guaranteed: {junk_up}")
        promoted = promote_settled_copied(
            self.backup_root, self.manifest_path, manifest
        )
        if promoted:
            self.log(f"manifest: поднял settled → guaranteed: {promoted}")
        dropped = drop_sync_junk(self.backup_root)
        if dropped:
            self.log(f"служебные файлы убрал из очереди iCloud: {dropped}")
        dirtied = dirty_stale_packages(self.backup_root)
        if dirtied:
            self.log(f"подтолкнул пакеты iCloud: {dirtied}")
        trimmed = trim_large_backup_inflight(
            self.backup_root, self.state_dir, log=self.log
        )
        if trimmed:
            self.log(
                f"в CloudDocs не больше одного крупного, остальное в карантин: {trimmed}"
            )
        walk_q = backup_local_queue_snapshot(self.backup_root)
        inflight = int(walk_q.get("bytes") or 0)
        restored = 0
        if int(walk_q.get("files") or 0) == 0 and inflight < QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES:
            restored = restore_quarantine_locals_to_backup(
                self.backup_root, self.state_dir, log=self.log
            )
        if restored:
            self.log(f"вернул из карантина в iCloud: {restored}")
        post_trim = trim_large_backup_inflight(
            self.backup_root, self.state_dir, log=self.log
        )
        if post_trim:
            self.log(f"после карантина оставил один крупный в CloudDocs: {post_trim}")
        self._maybe_resolve_conflicts(force=True)

    def _maybe_resolve_conflicts(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_conflict_scan < CONFLICT_SCAN_INTERVAL_SEC:
            return
        self._last_conflict_scan = now
        conflicts = find_conflicts(self.backup_root)
        if not conflicts:
            return
        apply = os.environ.get("ICLOUD_CONFLICT_RESOLVE_APPLY", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        mode = "применить" if apply else "dry-run"
        self.log(f"конфликты iCloud в BACKUP: {len(conflicts)} ({mode})")
        resolve_all_conflicts(
            self.backup_root, strategy="newest", dry_run=not apply
        )

    def _maybe_heal_manifest(self) -> None:
        now = time.monotonic()
        if now - self._last_manifest_heal_at < 45.0:
            return
        self._last_manifest_heal_at = now
        manifest = load_manifest(self.manifest_path)
        demoted = demote_false_guaranteed(
            self.backup_root, self.manifest_path, manifest
        )
        if demoted:
            self.log(f"manifest: снял ложный guaranteed (ещё локально): {demoted}")
        yandex_up = promote_yandex_anchored(
            self.state_dir, self.backup_root, self.manifest_path, manifest
        )
        if yandex_up:
            self.log(f"manifest: якорь Яндекса → guaranteed: {yandex_up}")
        junk_up = promote_evicted_junk_copied(
            self.backup_root, self.manifest_path, manifest
        )
        if junk_up:
            self.log(f"manifest: evicted junk → guaranteed: {junk_up}")
        promoted = promote_settled_copied(
            self.backup_root, self.manifest_path, manifest
        )
        if promoted:
            self.log(f"manifest: поднял settled → guaranteed: {promoted}")

    def _maybe_batch_heal(self) -> None:
        view = bird_upload_view(probe_busy=True)
        if not view.get("stalled"):
            return
        healed = heal_locals_via_offload_batch(self.backup_root, log=self.log)
        if healed:
            self.log(f"batch-заливка: без перезаписи байтов: {healed}")

    def _pull_from_quarantine(self) -> bool:
        trim_large_backup_inflight(self.backup_root, self.state_dir, log=self.log)
        inflight = int(backup_local_queue_snapshot(self.backup_root).get("bytes") or 0)
        if inflight >= QUARANTINE_RESTORE_MAX_INFLIGHT_BYTES:
            return False
        restored = restore_quarantine_locals_to_backup(
            self.backup_root, self.state_dir, log=self.log
        )
        if restored:
            self.log(f"из карантина в очередь заливки: {restored}")
        post_trim = trim_large_backup_inflight(
            self.backup_root, self.state_dir, log=self.log
        )
        if post_trim:
            self.log(f"после карантина оставил один крупный в CloudDocs: {post_trim}")
        return restored > 0

    def _quarantine_pending(self) -> bool:
        return quarantine_has_pending(self.state_dir)

    def _mirror_yandex_backlog(self, *, force: bool = False) -> None:
        if not yandex_mirror_enabled():
            return
        now = time.monotonic()
        if (
            not force
            and self._last_yandex_backlog_at
            and (now - self._last_yandex_backlog_at) < YANDEX_BACKLOG_RETRY_SEC
        ):
            return
        self._last_yandex_backlog_at = now
        summary = run_yandex_mirror_for_failed_uploads(
            self.state_dir,
            self.backup_root,
            stop_on_no_space=False,
        )
        c = int(summary.get("copied") or 0)
        f = int(summary.get("failed") or 0)
        if c or f:
            self.log(
                f"yandex backlog: copied={c} skipped={summary.get('skipped_exists')} "
                f"failed={f}"
            )

    def _yandex_pending_left(self) -> bool:
        return int(yandex_route_totals(self.state_dir).get("pending_files") or 0) > 0

    def run(self) -> None:
        self.log("пайплайн заливки запущен")
        ensure_bird_stall_watch()
        write_upload_control(self.state_dir, stop=False, paused=False)
        self._initial_reclaim()
        self._mirror_yandex_backlog()

        while not self._stop_check():
            self._maybe_heal_manifest()
            manifest = load_manifest(self.manifest_path)
            paths = collect_material_upload_paths(self.backup_root, manifest)
            self._refresh_plan_meters(manifest, paths)
            copy_st = load_status_file(self.copy_status_path)
            copy_active = copy_job_active(copy_st)

            if not paths and not copy_active:
                if self._pull_from_quarantine():
                    continue
                if self._quarantine_pending():
                    self.set_phase(
                        "idle",
                        "карантин: следующий крупный файл после освобождения очереди",
                    )
                    self.flush_status(force=True, paths=paths)
                    time.sleep(UPLOAD_POLL_SEC)
                    continue
                self._mirror_yandex_backlog()
                if self._yandex_pending_left():
                    self.set_phase(
                        "idle",
                        "очередь зеркала Яндекса: жду источник",
                    )
                    self.flush_status(force=True, paths=paths)
                    time.sleep(UPLOAD_POLL_SEC)
                    continue
                self.set_phase("done", "очередь локальной папки пуста, копирование не идёт")
                self.log("завершение: очередь пуста и копирование не активно")
                break

            if not paths:
                if self._pull_from_quarantine():
                    continue
                self.set_phase("idle", "жду новые файлы от копирования")
                self.flush_status(force=True, paths=paths)
                time.sleep(UPLOAD_POLL_SEC)
                continue

            if self._pause_check():
                self.set_phase("paused", "заливка на паузе")
                self.flush_status(force=True, paths=paths)
                time.sleep(0.5)
                continue

            self._maybe_resolve_conflicts()

            ok, detail = icloud_reachable()
            if not ok:
                self._on_cloud_link(False, detail)
                time.sleep(UPLOAD_POLL_SEC)
                continue

            self._maybe_batch_heal()

            by_dest = {
                path: self._entry_for_path(path, manifest) for path in paths
            }

            def on_settled(path: Path, stage: str, by_dest=by_dest) -> None:
                ent = by_dest.get(path)
                if ent:
                    promote_manifest_stage(
                        self.manifest_path,
                        ent,
                        stage,
                        manifest,
                        backup_root=self.backup_root,
                    )
                    if stage == "guaranteed":
                        with self._lock:
                            sz = int(
                                (manifest.get(ent.key) or {}).get("size")
                                or ent.size
                            )
                            self._plan_dataless_bytes += sz

            batch_size = min(len(paths), 120)
            chunk = paths[:batch_size]
            self.set_phase("waiting_upload", f"заливка iCloud, файлов: {len(chunk)}")
            fail_reason: dict[Path, str] = {}
            try:
                wait_upload(
                    chunk,
                    pause_check=self._pause_check,
                    replan_check=lambda: False,
                    on_settled=on_settled,
                    on_link=self._on_cloud_link,
                    on_progress=self.note_activity,
                    backup_root=self.backup_root,
                    state_dir=self.state_dir,
                )
            except TimeoutError as exc:
                self.log(f"таймаут заливки: {exc}")
                for path in chunk:
                    if upload_still_local(path):
                        fail_reason[path] = f"таймаут ожидания iCloud: {exc}"

            still_local = [p for p in chunk if upload_still_local(p)]
            if still_local:
                self.log(f"на Mac ещё {len(still_local)} файлов из пачки")
            if not still_local:
                self.set_phase("evicting", f"освобождение диска, файлов: {len(chunk)}")
                evict_errors = evict_paths(
                    chunk,
                    on_settled=on_settled,
                    on_progress=self.note_activity,
                )
                for err in evict_errors:
                    if ":" not in err:
                        continue
                    path_s, _msg = err.split(":", 1)
                    path = Path(path_s.strip())
                    if upload_still_local(path):
                        fail_reason[path] = (
                            "не удалось подтвердить заливку перед освобождением диска"
                        )

            for path in chunk:
                if not upload_still_local(path):
                    continue
                try:
                    path.relative_to(self.backup_root)
                except ValueError:
                    continue
                ent = by_dest.get(path) or self._entry_for_path(path, manifest)
                if ent is None:
                    ent = entry_for_backup_path(
                        self.backup_root, path, manifest
                    )
                if ent is None:
                    continue
                move_failed_upload_to_shelf(
                    path,
                    backup_root=self.backup_root,
                    state_dir=self.state_dir,
                    entry=ent,
                    reason=fail_reason.get(
                        path, "заливка в iCloud не завершилась"
                    ),
                    log=self.log,
                )
            self._mirror_yandex_backlog()
            self.flush_status(force=True)

        self._current_file = ""
        if not self._stop_check():
            write_upload_control(self.state_dir, stop=True)
        pid_path = self.state_dir / "icloud_upload.pid"
        if upload_worker_alive(self.state_dir):
            try:
                if int(pid_path.read_text().strip()) == os.getpid():
                    pid_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pid_path.unlink(missing_ok=True)


def datetime_now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%H:%M:%S")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    ap.add_argument(
        "--force",
        action="store_true",
        help="остановить уже запущенный worker и стартовать заново",
    )
    args = ap.parse_args()
    state_dir = args.state_dir.resolve()
    log_path = state_dir / "icloud_upload.log"
    status_path = state_dir / "upload_status.json"
    pid_path = state_dir / "icloud_upload.pid"

    from icloud_upload_lifecycle import (  # noqa: PLC0415
        stop_upload_worker,
        upload_worker_alive,
        upload_worker_pid,
    )

    other = upload_worker_pid(state_dir)
    if upload_worker_alive(state_dir) and other not in (None, os.getpid()):
        if not args.force:
            print(
                f"upload worker уже работает (pid {other}), второй не запускаю.",
                file=sys.stderr,
            )
            print(f"  лог:    tail -f {log_path}", file=sys.stderr)
            print(f"  статус: {status_path}", file=sys.stderr)
            print(
                "  перезапуск: python3 scripts/icloud_upload_worker.py --force",
                file=sys.stderr,
            )
            return 0
        stop_upload_worker(state_dir)

    state_dir.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    print(f"upload worker pid {os.getpid()} (Ctrl+C — остановка)", file=sys.stderr)
    print(f"  лог:    tail -f {log_path}", file=sys.stderr)
    print(f"  статус: {status_path}", file=sys.stderr)

    worker = UploadWorker(state_dir, args.backup_root)
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.log("прервано")
        print("\nостановлено", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())