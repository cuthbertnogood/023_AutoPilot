#!/usr/bin/env python3
"""Ручной догон Yandex для очереди «Не в iCloud».

В обычной работе зеркало вызывается из пайплайна заливки (icloud_upload_worker)
при каждом сбое подтверждения iCloud. Этот скрипт — для бэклога или no_space.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from icloud_offload_work import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    DEFAULT_STATE_DIR,
    YANDEX_KDATA_ROOT,
    run_yandex_mirror_for_failed_uploads,
    run_yandex_mirror_local_queue_remainder,
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=(
            "Скопировать в Yandex.Disk …/BACKUP/k-data файлы, для которых заливка "
            "в iCloud не подтверждена."
        )
    )
    p.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"каталог состояния offload (по умолчанию {DEFAULT_STATE_DIR})",
    )
    p.add_argument(
        "--backup-root",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help="корень BACKUP в iCloud Drive (BACKUP_V2)",
    )
    p.add_argument(
        "--dest",
        type=Path,
        default=YANDEX_KDATA_ROOT,
        help="корень на Yandex Disk",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="только показать план, без копирования и без записи журналов",
    )
    p.add_argument(
        "--continue-on-no-space",
        action="store_true",
        help="не останавливаться на первом нехватке места на диске Mac",
    )
    p.add_argument(
        "--local-queue",
        action="store_true",
        help="разово: остаток очереди BACKUP (copied/uploaded с локальными байтами) → якорь Яндекса",
    )
    p.add_argument(
        "--min-bytes",
        type=int,
        default=0,
        help="только файлы не меньше N байт (с --local-queue); 0 = без порога",
    )
    p.add_argument(
        "--include-guaranteed",
        action="store_true",
        help="с --local-queue: брать и ложный guaranteed, пока байты ещё на Mac",
    )
    p.add_argument(
        "--key",
        action="append",
        default=[],
        metavar="VOLUME:REL",
        help="с --local-queue: только эти ключи, без обхода BACKUP (можно повторять)",
    )
    args = p.parse_args(argv)

    if args.local_queue:
        summary = run_yandex_mirror_local_queue_remainder(
            args.state_dir,
            args.backup_root,
            dry_run=args.dry_run,
            stop_on_no_space=not args.continue_on_no_space,
            dest_root=args.dest,
            min_bytes=args.min_bytes,
            include_guaranteed=args.include_guaranteed,
            keys=args.key or None,
        )
    else:
        summary = run_yandex_mirror_for_failed_uploads(
            args.state_dir,
            args.backup_root,
            dry_run=args.dry_run,
            stop_on_no_space=not args.continue_on_no_space,
            dest_root=args.dest,
        )
    gb = summary["planned_bytes"] / 1e9
    mode = "dry-run" if summary["dry_run"] else "run"
    print(
        f"{mode}: {summary['planned_files']} files, {gb:.2f} GB -> {summary['dest_root']}",
        flush=True,
    )
    for row in summary["rows"]:
        print(f"{row['status']}: {row['key']}", flush=True)
    print(
        "done "
        f"copied={summary['copied']} "
        f"skipped={summary['skipped_exists']} "
        f"failed={summary['failed']}",
        flush=True,
    )
    if not summary["dry_run"] and summary["rows"]:
        print(f"log: {summary['manifest_log']}", flush=True)
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())