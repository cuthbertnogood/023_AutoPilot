#!/usr/bin/env python3
"""AutoPilot CLI: pass planning, encode, YouTube upload."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from autopilot.legacy import preview_legacy_import, run_legacy_import  # noqa: E402
from autopilot.registry import RegistryError, is_initialized, pull_ff_only  # noqa: E402
from autopilot.runner import (  # noqa: E402
    PassRunnerError,
    _parse_modes,
    check_environment,
    pass_dir_for,
    prepare_plan,
    request_stop,
    run_pass,
    spawn_worker,
    write_status,
)
from autopilot.planner import load_manifest  # noqa: E402
from autopilot.youtube import check_ready, run_browser_auth, seed_oauth_from_legacy  # noqa: E402
from autopilot_paths import (  # noqa: E402
    autopilot_legacy_probe_cache,
    autopilot_registry_clone,
    sd_card_mount,
)


def cmd_check(_: argparse.Namespace) -> int:
    env = check_environment()
    print(json.dumps(env, indent=2, ensure_ascii=False))
    ok = (
        env.get("registry_initialized")
        and env.get("youtube_ready")
        and "sd_error" not in env
        and "media_error" not in env
    )
    return 0 if ok else 1


def cmd_auth(_: argparse.Namespace) -> int:
    seed_oauth_from_legacy()
    run_browser_auth()
    ok, detail = check_ready()
    print(detail)
    return 0 if ok else 1


def cmd_import_legacy(args: argparse.Namespace) -> int:
    repo = autopilot_registry_clone()
    card = Path(sd_card_mount())
    probe = autopilot_legacy_probe_cache()
    tolerant = args.tolerant
    try:
        if args.dry_run:
            preview = preview_legacy_import(card, probe_cache=probe, tolerant=tolerant)
            print(f"publications={len(preview.publications)} clips={preview.clip_count}")
            if preview.disputed:
                print("disputed:")
                for line in preview.disputed:
                    print(" ", line)
                return 1
            return 0
        preview = run_legacy_import(
            repo, card, probe_cache=probe, dry_run=False, tolerant=tolerant
        )
        print(f"imported publications={len(preview.publications)} clips={preview.clip_count}")
        return 0
    except RegistryError as exc:
        print(exc, file=sys.stderr)
        return 1


def cmd_plan(args: argparse.Namespace) -> int:
    try:
        modes = _parse_modes(getattr(args, "modes", None))
        manifest = prepare_plan(
            pass_id=args.pass_id,
            profile=args.profile,
            privacy=args.privacy,
            skip_disk_check=args.skip_disk_check,
            modes=modes,
            max_trips=max(0, int(getattr(args, "max_trips", 0) or 0)),
        )
        print(f"pass_id={manifest.pass_id} publications={len(manifest.publications)}")
        for p in manifest.publications:
            ch = len(p.chapters)
            print(
                f"  [{p.index}] {p.mode} {p.duration_s/3600:.2f}h "
                f"segs={len(p.segments)} chapters={ch} -> {p.output_rel}"
            )
        return 0
    except (PassRunnerError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1


def cmd_watch(args: argparse.Namespace) -> int:
    from autopilot.runner import watch_pass

    return watch_pass(args.pass_id)


def cmd_run(args: argparse.Namespace) -> int:
    if args.pass_id:
        pass_id = args.pass_id
    else:
        passes = sorted(Path(pass_dir_for("x")).parent.glob("*/manifest.json"))
        if not passes:
            print("No pass planned", file=sys.stderr)
            return 1
        pass_id = passes[-1].parent.name
    if args.foreground:
        try:
            run_pass(pass_id, resume=not args.no_resume)
            return 0
        except (PassRunnerError, RegistryError, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 1
    pid = spawn_worker(pass_id, resume=not args.no_resume)
    try:
        from autopilot.supervise import ensure_web_agent

        ensure_web_agent()
    except Exception as exc:  # noqa: BLE001
        print(f"web agent skipped: {exc}", file=sys.stderr)
    print(f"worker pid={pid} pass_id={pass_id}")
    return 0


def cmd_run_worker(args: argparse.Namespace) -> int:
    try:
        run_pass(args.pass_id, resume=not args.no_resume)
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1


def cmd_status(args: argparse.Namespace) -> int:
    pass_dir = pass_dir_for(args.pass_id) if args.pass_id else None
    if pass_dir is None:
        root = pass_dir_for("x").parent
        manifests = sorted(root.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime)
        if not manifests:
            print("no passes")
            return 0
        pass_dir = manifests[-1].parent
    if (pass_dir / "status.json").is_file():
        print((pass_dir / "status.json").read_text(encoding="utf-8"))
    elif (pass_dir / "manifest.json").is_file():
        print((pass_dir / "manifest.json").read_text(encoding="utf-8"))
    else:
        print(f"not found: {pass_dir}")
        return 1
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    request_stop(pass_dir_for(args.pass_id))
    print("stop requested")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from autopilot.web import main as web_main

    return web_main(["--port", str(args.port), *(["--open"] if args.open else [])])


def cmd_selftest(args: argparse.Namespace) -> int:
    from autopilot.selftest import run_selftest

    try:
        run_selftest(skip_upload=args.skip_upload)
        print("selftest ok" if not args.skip_upload else "selftest plan ok")
        return 0
    except Exception as exc:
        print(f"selftest failed: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="autopilot_cli.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check").set_defaults(func=cmd_check)
    sub.add_parser("auth").set_defaults(func=cmd_auth)

    p_imp = sub.add_parser("import-legacy")
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.add_argument(
        "--tolerant",
        action="store_true",
        help="Allow partial legacy merge mismatches (not ADR 0010 default)",
    )
    p_imp.set_defaults(func=cmd_import_legacy)

    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--pass-id")
    p_plan.add_argument("--profile", choices=("fast", "quality"), default="fast")
    p_plan.add_argument("--privacy", choices=("private", "unlisted", "public"), default="private")
    p_plan.add_argument("--skip-disk-check", action="store_true")
    p_plan.add_argument(
        "--modes",
        help="Comma-separated modes to plan (default: Normal,Event,Parking)",
    )
    p_plan.add_argument(
        "--max-trips",
        type=int,
        default=0,
        help="Normal only: include first N trips after registry filter (0=all)",
    )
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser("run")
    p_run.add_argument("--pass-id")
    p_run.add_argument("--foreground", action="store_true")
    p_run.add_argument("--no-resume", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_rw = sub.add_parser("run-worker")
    p_rw.add_argument("--pass-id", required=True)
    p_rw.add_argument("--no-resume", action="store_true")
    p_rw.set_defaults(func=cmd_run_worker)

    p_st = sub.add_parser("status")
    p_st.add_argument("--pass-id")
    p_st.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--pass-id", required=True)
    p_stop.set_defaults(func=cmd_stop)

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("--pass-id", required=True)
    p_watch.set_defaults(func=cmd_watch)

    p_web = sub.add_parser("web")
    p_web.add_argument("--port", type=int, default=8794)
    p_web.add_argument("--open", action="store_true")
    p_web.set_defaults(func=cmd_web)

    p_self = sub.add_parser("selftest")
    p_self.add_argument("--skip-upload", action="store_true")
    p_self.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())