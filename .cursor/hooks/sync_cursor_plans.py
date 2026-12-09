#!/usr/bin/env python3
"""Keep ~/.cursor/plans and <workspace>/.cursor/plans aligned.

Cursor CreatePlan writes to the global plans dir. This hook copies plans that
belong to the current workspace into the project tree, and copies a newer
local plan back so an edit on either side is kept.

Triggers (hooks.json): afterFileEdit, sessionStart, stop, sessionEnd.
Opt-out: SYNC_CURSOR_PLANS=0
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

# Content markers that strongly identify this workspace (no PII / account numbers).
STRONG_MARKERS = (
    "023_AutoPilot",
    "data_sources.yaml",
    "Input/Info/",
    "CARD_SUMMARY_from_sd",
    "bench_web_dashboard",
    "concat_normal_run.py",
    "sd_card_map.py",
)


def repo_root(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(40):
        if (cur / ".git").is_dir() or (cur / ".cursor" / "hooks.json").is_file():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def belongs_to_workspace(text: str, workspace: Path) -> bool:
    ws = str(workspace)
    if ws in text:
        return True
    name = workspace.name
    if f"/{name}/" in text or f"`{name}`" in text or f"«{name}»" in text:
        return True
    return any(m in text for m in STRONG_MARKERS)


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def global_plans_dir() -> Path:
    return Path.home() / ".cursor" / "plans"


def local_plans_dir(workspace: Path) -> Path:
    return workspace / ".cursor" / "plans"


def is_plan_name(name: str) -> bool:
    return name.endswith(".plan.md") and not name.startswith(".")


def edited_path(payload: dict) -> Path | None:
    raw = payload.get("file_path") or payload.get("filePath") or payload.get("path")
    if not raw and isinstance(payload.get("uri"), str):
        raw = payload["uri"]
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.startswith("file://"):
        from urllib.parse import unquote, urlparse

        text = unquote(urlparse(text).path)
    return Path(text)


def pair_for(path: Path, workspace: Path) -> tuple[Path, Path] | None:
    if not is_plan_name(path.name):
        return None
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    gdir = global_plans_dir().resolve()
    ldir = local_plans_dir(workspace).resolve()
    if resolved.parent == gdir:
        return resolved, ldir / resolved.name
    if resolved.parent == ldir:
        return gdir / resolved.name, resolved
    return None


def plan_title(text: str) -> str | None:
    for line in text.splitlines()[:40]:
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    return None


def same_plan(left: str, right: str) -> bool:
    a, b = plan_title(left), plan_title(right)
    return bool(a and b and a == b)


def copy_plan(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def sync_pair(
    global_path: Path,
    local_path: Path,
    workspace: Path,
    *,
    prefer: Path | None = None,
) -> str | None:
    """Return a short status line when a copy happens. None if unchanged."""
    g_ok = global_path.is_file()
    l_ok = local_path.is_file()
    if not g_ok and not l_ok:
        return None

    if g_ok and not l_ok:
        if not belongs_to_workspace(read_text(global_path), workspace):
            return None
        copy_plan(global_path, local_path)
        return f"↓ {global_path.name}"

    if l_ok and not g_ok:
        copy_plan(local_path, global_path)
        return f"↑ {local_path.name}"

    g_text = read_text(global_path)
    l_text = read_text(local_path)
    if g_text == l_text:
        return None

    # Same filename in the global store may belong to another project.
    # Update it only when the text is this workspace or both sides share a plan title.
    if not belongs_to_workspace(g_text, workspace) and not same_plan(g_text, l_text):
        print(
            f"sync_cursor_plans: skip {global_path.name} (global plan is not this workspace)",
            file=sys.stderr,
        )
        return None

    src: Path | None = None
    if prefer is not None:
        try:
            pref = prefer.resolve()
        except OSError:
            pref = prefer
        if pref == global_path.resolve():
            src = global_path
        elif pref == local_path.resolve():
            src = local_path
    if src is None:
        try:
            g_m = global_path.stat().st_mtime
            l_m = local_path.stat().st_mtime
        except OSError:
            return None
        if g_m > l_m + 0.5:
            src = global_path
        elif l_m > g_m + 0.5:
            src = local_path
        else:
            print(
                f"sync_cursor_plans: skip {global_path.name} (both differ, mtimes too close)",
                file=sys.stderr,
            )
            return None

    dst = local_path if src == global_path else global_path
    copy_plan(src, dst)
    arrow = "↓" if src == global_path else "↑"
    return f"{arrow} {src.name}"


def sync_all(workspace: Path) -> list[str]:
    gdir = global_plans_dir()
    ldir = local_plans_dir(workspace)
    ldir.mkdir(parents=True, exist_ok=True)
    names: set[str] = set()
    if gdir.is_dir():
        names.update(p.name for p in gdir.glob("*.plan.md") if is_plan_name(p.name))
    if ldir.is_dir():
        names.update(p.name for p in ldir.glob("*.plan.md") if is_plan_name(p.name))

    copied: list[str] = []
    for name in sorted(names):
        try:
            line = sync_pair(gdir / name, ldir / name, workspace)
        except OSError as exc:
            print(f"sync_cursor_plans: failed {name}: {exc}", file=sys.stderr)
            continue
        if line:
            copied.append(line)
    return copied


def sync_edited(workspace: Path, path: Path) -> list[str]:
    pair = pair_for(path, workspace)
    if pair is None:
        return []
    try:
        line = sync_pair(*pair, workspace, prefer=path)
    except OSError as exc:
        print(f"sync_cursor_plans: failed {path.name}: {exc}", file=sys.stderr)
        return []
    return [line] if line else []


def write_stamp(workspace: Path) -> None:
    stamp = workspace / ".cursor" / "plans" / ".sync_session_start"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{time.time():.3f}\n", encoding="utf-8")


def main() -> int:
    if os.environ.get("SYNC_CURSOR_PLANS", "1") in ("0", "false", "False", "no"):
        return 0

    payload: dict = {}
    raw = sys.stdin.read()
    if raw.strip():
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            print("sync_cursor_plans: invalid JSON on stdin", file=sys.stderr)

    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    cwd_raw = payload.get("cwd") or payload.get("workspace_roots") or os.getcwd()
    if isinstance(cwd_raw, list) and cwd_raw:
        cwd_raw = cwd_raw[0]
    start = Path(str(cwd_raw) or os.getcwd())
    workspace = repo_root(start) or start.resolve()

    if event == "afterFileEdit":
        edited = edited_path(payload)
        copied = sync_edited(workspace, edited) if edited else []
    else:
        copied = sync_all(workspace)

    if event == "sessionStart":
        write_stamp(workspace)
        msg = (
            "Plans stay aligned between `~/.cursor/plans` and `.cursor/plans/` "
            "(hook sync_cursor_plans on edit and on session boundaries). "
            "See docs/PROJECT_CONFIGURATION.md. The newer file wins."
        )
        if copied:
            msg += " Synced: " + ", ".join(copied[:8])
            if len(copied) > 8:
                msg += f" (+{len(copied) - 8})"
        print(json.dumps({"additional_context": msg}))
    elif copied:
        print(f"sync_cursor_plans: {len(copied)} updated", file=sys.stderr)
        for name in copied:
            print(f"  {name}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())