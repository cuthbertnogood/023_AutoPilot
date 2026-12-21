#!/usr/bin/env python3
"""Clean bench work dirs, stop/spawn bench runner (for dashboard restart)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from autopilot_paths import (  # noqa: E402
    bench_cache_root,
    bench_work_subdir,
    configured_bench_merge_out_dir,
    configured_bench_publish_dir,
    configured_bench_stage_dir,
    configured_bench_work_dir,
    configured_media_root,
    load_paths_config,
    media_root_subdir,
    media_volume_mount,
    sd_card_mount,
)
from kingston_volumes import (  # noqa: E402
    KINGSTON_VOLUMES,
    guard_no_kingston_write,
    remount_readwrite,
    under_kingston_data,
    volume_is_readonly,
)
OUTPUT_BENCH_DIR = ROOT / "Output" / "Bench"
BENCH_SCRIPT = ROOT / "scripts" / "bench_mp4_merge_vs_ffmpeg.py"
RUN_PID = "bench_run.pid"
LAUNCH_FILE = "bench_launch.json"
RUN_LOG = "bench_run.log"
CONTROL_FILE = "bench_control.json"

# Off: AUTOPILOT_MEDIA_WRITES=0. Пути: paths.json, paths.local.json, env (см. docs/PROJECT_CONFIGURATION.md).
MEDIA_WRITES_ENABLED = True
LEGACY_BENCH_CACHE_MARKER = "/Library/Caches/023_AutoPilot/bench/"

DEFAULT_MOUNT = sd_card_mount()

_MEDIA_ROOT_ERR = (
    "Том медиа-корня не смонтирован: {vol} — проверьте paths.json (media.volume_mount) "
    "или AUTOPILOT_MEDIA_VOLUME / AUTOPILOT_MEDIA_ROOT."
)
_MEDIA_WRITES_OFF = (
    "Запись в медиа-корень отключена (AUTOPILOT_MEDIA_WRITES=0 или MEDIA_WRITES_ENABLED)."
)


def media_writes_enabled() -> bool:
    env = os.environ.get("AUTOPILOT_MEDIA_WRITES", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return MEDIA_WRITES_ENABLED


def enable_kingston_bench_writes_env() -> None:
    """Bench may write only under …/AutoPilot/bench on Kingston (offload stays read-only)."""
    os.environ["AUTOPILOT_KINGSTON_RW"] = "1"


def is_legacy_internal_bench_work_dir(path: Path) -> bool:
    try:
        return LEGACY_BENCH_CACHE_MARKER in str(path.expanduser().resolve())
    except OSError:
        return False


def media_root() -> Path:
    """Heavy media outside the repo (staged clips, bench out, trips, dual)."""
    override = os.environ.get("AUTOPILOT_MEDIA_ROOT")
    if override:
        root = Path(override).expanduser().resolve()
        if not root.is_dir():
            print(
                f"AUTOPILOT_MEDIA_ROOT must be an existing directory: {root}",
                file=sys.stderr,
            )
            raise SystemExit(1)
        guard_no_kingston_write(root, what="AUTOPILOT_MEDIA_ROOT")
        return root

    if not media_writes_enabled():
        print(_MEDIA_WRITES_OFF, file=sys.stderr)
        raise SystemExit(1)

    vol = media_volume_mount()
    if not vol.is_mount():
        print(_MEDIA_ROOT_ERR.format(vol=vol), file=sys.stderr)
        raise SystemExit(1)

    root = (vol / media_root_subdir()).resolve()
    if under_kingston_data(root):
        enable_kingston_bench_writes_env()
    guard_no_kingston_write(root, what="media_root")
    root.mkdir(parents=True, exist_ok=True)
    return root


def default_work_dir() -> Path:
    return (media_root() / Path(bench_work_subdir())).resolve()


def bench_split_paths_enabled() -> bool:
    env = os.environ.get("AUTOPILOT_BENCH_SPLIT", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    cfg = load_paths_config().get("bench", {})
    if isinstance(cfg, dict) and cfg.get("split_stage_out") is False:
        return False
    return True


def default_bench_stage_dir() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH_STAGE_DIR", "").strip()
    if env:
        path = Path(env).expanduser().resolve()
    else:
        path = configured_bench_stage_dir().expanduser().resolve()
    guard_no_kingston_write(path, what="bench stage_dir")
    return path


def default_bench_merge_dir() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH_MERGE_DIR", "").strip()
    if env:
        path = Path(env).expanduser().resolve()
    else:
        path = configured_bench_merge_out_dir().expanduser().resolve()
    guard_no_kingston_write(path, what="bench merge_dir")
    return path


def default_bench_publish_dir() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH_PUBLISH_DIR", "").strip()
    if env:
        path = Path(env).expanduser().resolve()
    elif os.environ.get("AUTOPILOT_BENCH_OUT_DIR", "").strip():
        path = Path(os.environ["AUTOPILOT_BENCH_OUT_DIR"]).expanduser().resolve()
    else:
        cfg = load_paths_config().get("bench", {})
        pd_cfg = None
        if isinstance(cfg, dict):
            pd_cfg = cfg.get("publish_dir") or cfg.get("out_dir")
        if isinstance(pd_cfg, str) and pd_cfg.strip():
            path = Path(pd_cfg.strip()).expanduser().resolve()
        else:
            path = (media_root() / Path(bench_work_subdir()) / "out").resolve()
    if under_kingston_data(path):
        enable_kingston_bench_writes_env()
    guard_no_kingston_write(path, what="bench publish_dir")
    return path


def _path_under_bench_cache(path: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(
            bench_cache_root().expanduser().resolve()
        )
        return True
    except (ValueError, OSError):
        return False


@dataclass(frozen=True)
class BenchDirs:
    stage_dir: Path
    merge_dir: Path
    publish_dir: Path

    @property
    def out_dir(self) -> Path:
        """Merge workspace (internal); not the external archive."""
        return self.merge_dir

    @property
    def work_dir(self) -> Path:
        return self.merge_dir.parent


def _guard_bench_out(path: Path) -> Path:
    if under_kingston_data(path):
        enable_kingston_bench_writes_env()
    guard_no_kingston_write(path, what="bench out_dir")
    return path


def _bench_dirs_from_parts(
    stage: Path,
    merge: Path,
    publish: Path,
) -> BenchDirs:
    guard_no_kingston_write(stage, what="bench stage_dir")
    guard_no_kingston_write(merge, what="bench merge_dir")
    return BenchDirs(
        stage.expanduser().resolve(),
        merge.expanduser().resolve(),
        _guard_bench_out(publish.expanduser().resolve()),
    )


def resolve_bench_dirs(
    *,
    work_dir: Path | None = None,
    stage_dir: Path | None = None,
    merge_dir: Path | None = None,
    publish_dir: Path | None = None,
    out_dir: Path | None = None,
    from_launch: Any = None,
) -> BenchDirs:
    launch: dict[str, Any] = {}
    if isinstance(from_launch, dict):
        launch = from_launch
    elif from_launch:
        launch = {"work_dir": from_launch}

    def _launch_path(key: str) -> Path | None:
        raw = launch.get(key)
        if not raw or not str(raw).strip():
            return None
        return Path(str(raw)).expanduser().resolve()

    if stage_dir is not None and merge_dir is not None and publish_dir is not None:
        return _bench_dirs_from_parts(stage_dir, merge_dir, publish_dir)

    if stage_dir is not None and (publish_dir is not None or out_dir is not None):
        pub = publish_dir or out_dir
        assert pub is not None
        md = merge_dir or (
            default_bench_merge_dir()
            if bench_split_paths_enabled()
            else pub.expanduser().resolve()
        )
        return _bench_dirs_from_parts(stage_dir, md, pub)

    ls = stage_dir or _launch_path("stage_dir")
    lm = merge_dir or _launch_path("merge_dir")
    lp = publish_dir or _launch_path("publish_dir") or out_dir or _launch_path("out_dir")
    if ls and lm and lp:
        return _bench_dirs_from_parts(ls, lm, lp)
    if ls and lp and bench_split_paths_enabled():
        return _bench_dirs_from_parts(ls, default_bench_merge_dir(), lp)

    if work_dir is not None:
        root = work_dir.expanduser().resolve()
        if under_kingston_data(root):
            enable_kingston_bench_writes_env()
        guard_no_kingston_write(root, what="bench work_dir")
        if bench_split_paths_enabled():
            if root.name == "work":
                pub = root / "out"
            elif root.name == "out":
                pub = root
            else:
                pub = root / "out"
            return _bench_dirs_from_parts(
                default_bench_stage_dir(),
                default_bench_merge_dir(),
                pub,
            )
        od = root / "out"
        return _bench_dirs_from_parts(root / "staged", od, od)

    lw = _launch_path("work_dir")
    if lw and not is_legacy_internal_bench_work_dir(lw) and bench_split_paths_enabled():
        if lw.name == "work":
            pub = lw / "out"
        elif lw.name == "out":
            pub = lw
        else:
            pub = configured_bench_publish_dir()
        return _bench_dirs_from_parts(
            default_bench_stage_dir(),
            default_bench_merge_dir(),
            pub,
        )

    if bench_split_paths_enabled():
        return _bench_dirs_from_parts(
            default_bench_stage_dir(),
            default_bench_merge_dir(),
            default_bench_publish_dir(),
        )

    root = default_work_dir()
    od = root / "out"
    return _bench_dirs_from_parts(root / "staged", od, od)


def resolve_bench_dirs_configured() -> BenchDirs:
    """paths.json only — без проверки монтирования внешнего тома."""
    if bench_split_paths_enabled():
        return BenchDirs(
            configured_bench_stage_dir().expanduser().resolve(),
            configured_bench_merge_out_dir().expanduser().resolve(),
            configured_bench_publish_dir().expanduser().resolve(),
        )
    root = configured_media_root() / Path(bench_work_subdir())
    od = root / "out"
    return BenchDirs(root / "staged", od, od)


_PUBLISH_CHUNK = 8 * 1024 * 1024


def publish_bench_output(
    src: Path,
    publish_dir: Path,
    *,
    on_progress: Callable[[int, int, float], None] | None = None,
    wait_pause: Callable[[], None] | None = None,
) -> Path:
    """Copy finished mp4 from internal merge dir to external archive (then delete src)."""
    src = src.expanduser().resolve()
    publish_dir = publish_dir.expanduser().resolve()
    prepare_bench_out_volume(publish_dir)
    dest = publish_dir / src.name
    if dest.exists():
        dest.unlink()
    total = src.stat().st_size
    if publish_dir.resolve() == src.parent.resolve():
        if dest != src:
            shutil.move(str(src), str(dest))
        if on_progress:
            on_progress(total, total, 0.0)
        return dest
    t0 = time.perf_counter()
    copied = 0
    with src.open("rb") as f_in, dest.open("wb") as f_out:
        while True:
            if wait_pause:
                wait_pause()
            chunk = f_in.read(_PUBLISH_CHUNK)
            if not chunk:
                break
            f_out.write(chunk)
            copied += len(chunk)
            if on_progress:
                on_progress(copied, total, time.perf_counter() - t0)
    src.unlink(missing_ok=True)
    if on_progress and copied < total:
        on_progress(total, total, time.perf_counter() - t0)
    return dest


def enrich_launch_config(launch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(launch)
    try:
        kwargs: dict[str, Any] = {}
        if merged.get("stage_dir"):
            kwargs["stage_dir"] = Path(str(merged["stage_dir"]))
        if merged.get("merge_dir"):
            kwargs["merge_dir"] = Path(str(merged["merge_dir"]))
        if merged.get("publish_dir"):
            kwargs["publish_dir"] = Path(str(merged["publish_dir"]))
        elif merged.get("out_dir"):
            kwargs["out_dir"] = Path(str(merged["out_dir"]))
        if kwargs:
            dirs = resolve_bench_dirs(**kwargs)
        elif merged.get("work_dir"):
            dirs = resolve_bench_dirs(work_dir=Path(str(merged["work_dir"])))
        else:
            dirs = resolve_bench_dirs_configured()
    except SystemExit:
        dirs = resolve_bench_dirs_configured()
    merged["stage_dir"] = str(dirs.stage_dir)
    merged["merge_dir"] = str(dirs.merge_dir)
    merged["publish_dir"] = str(dirs.publish_dir)
    merged["out_dir"] = str(dirs.publish_dir)
    merged["work_dir"] = str(dirs.work_dir)
    return merged


def resolve_work_dir(
    explicit: Path | None = None,
    from_launch: Any = None,
) -> Path:
    if explicit is not None:
        path = explicit.expanduser().resolve()
        if under_kingston_data(path):
            enable_kingston_bench_writes_env()
        guard_no_kingston_write(path, what="bench work_dir")
        return path
    if from_launch:
        launch_path = Path(str(from_launch)).expanduser()
        if launch_path.is_dir() and not is_legacy_internal_bench_work_dir(launch_path):
            path = launch_path.resolve()
            if under_kingston_data(path):
                enable_kingston_bench_writes_env()
            guard_no_kingston_write(path, what="bench work_dir")
            return path
    return default_work_dir()


def _volume_for_path(root: Path) -> Path | None:
    """Mounted volume root that contains root (longest match)."""
    best: Path | None = None
    try:
        resolved = root.resolve()
    except OSError:
        return None
    parts = resolved.parts
    for i in range(len(parts), 1, -1):
        candidate = Path(*parts[:i])
        if candidate.is_mount():
            best = candidate
            break
    return best


def prepare_bench_media_volume() -> Path:
    """Внешний том смонтирован и доступен на запись для AutoPilot/bench."""
    root = media_root()
    vol = _volume_for_path(root)
    if vol is None or not vol.is_mount():
        print(_MEDIA_ROOT_ERR.format(vol=media_volume_mount()), file=sys.stderr)
        raise SystemExit(1)
    if under_kingston_data(root):
        enable_kingston_bench_writes_env()
        for name, kvol in KINGSTON_VOLUMES:
            try:
                root.relative_to(kvol.resolve())
            except ValueError:
                continue
            if volume_is_readonly(kvol) is True:
                print(
                    f"том {name} только чтение — remount read-write для bench…",
                    file=sys.stderr,
                )
                ok, msg = remount_readwrite(kvol, log=lambda m: print(m, file=sys.stderr))
                if not ok:
                    print(f"Не удалось открыть {name} на запись: {msg}", file=sys.stderr)
                    raise SystemExit(1)
            break
    elif volume_is_readonly(vol) is True:
        print(f"том {vol.name} только чтение — remount read-write для bench…", file=sys.stderr)
        ok, msg = remount_readwrite(vol, log=lambda m: print(m, file=sys.stderr))
        if not ok:
            print(f"Не удалось открыть том на запись: {msg}", file=sys.stderr)
            raise SystemExit(1)
    work = default_work_dir()
    work.mkdir(parents=True, exist_ok=True)
    return root


def ensure_bench_stage_dir(stage_dir: Path) -> Path:
    stage_dir = stage_dir.expanduser().resolve()
    guard_no_kingston_write(stage_dir, what="bench stage_dir")
    stage_dir.mkdir(parents=True, exist_ok=True)
    return stage_dir


def prepare_bench_out_volume(out_dir: Path) -> Path:
    """External volume writable; merge output directory exists."""
    out_dir = out_dir.expanduser().resolve()
    vol = _volume_for_path(out_dir)
    cfg_vol = media_volume_mount()
    if vol is None or not vol.is_mount():
        try:
            out_dir.relative_to(cfg_vol.resolve())
        except (ValueError, OSError):
            guard_no_kingston_write(out_dir, what="bench out_dir")
            out_dir.mkdir(parents=True, exist_ok=True)
            return out_dir
        print(_MEDIA_ROOT_ERR.format(vol=cfg_vol), file=sys.stderr)
        raise SystemExit(1)
    if under_kingston_data(out_dir):
        enable_kingston_bench_writes_env()
        for name, kvol in KINGSTON_VOLUMES:
            try:
                out_dir.relative_to(kvol.resolve())
            except ValueError:
                continue
            if volume_is_readonly(kvol) is True:
                print(
                    f"том {name} только чтение — remount read-write для bench…",
                    file=sys.stderr,
                )
                ok, msg = remount_readwrite(kvol, log=lambda m: print(m, file=sys.stderr))
                if not ok:
                    print(f"Не удалось открыть {name} на запись: {msg}", file=sys.stderr)
                    raise SystemExit(1)
            break
    elif vol is not None and volume_is_readonly(vol) is True:
        print(f"том {vol.name} только чтение — remount read-write для bench…", file=sys.stderr)
        ok, msg = remount_readwrite(vol, log=lambda m: print(m, file=sys.stderr))
        if not ok:
            print(f"Не удалось открыть том на запись: {msg}", file=sys.stderr)
            raise SystemExit(1)
    guard_no_kingston_write(out_dir, what="bench out_dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def prepare_bench_layout(dirs: BenchDirs) -> None:
    ensure_bench_stage_dir(dirs.stage_dir)
    ensure_bench_stage_dir(dirs.merge_dir)
    prepare_bench_out_volume(dirs.publish_dir)


class ActiveTimer:
    """Elapsed time excluding user pause intervals."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()
        self._paused_at: float | None = None
        self._paused_total = 0.0

    def reset(self) -> None:
        self._t0 = time.perf_counter()
        self._paused_at = None
        self._paused_total = 0.0

    def pause(self) -> None:
        if self._paused_at is None:
            self._paused_at = time.perf_counter()

    def resume(self) -> None:
        if self._paused_at is not None:
            self._paused_total += time.perf_counter() - self._paused_at
            self._paused_at = None

    def elapsed(self) -> float:
        now = time.perf_counter()
        extra = (now - self._paused_at) if self._paused_at is not None else 0.0
        return max(0.0, now - self._t0 - self._paused_total - extra)


def read_bench_control(web_dir: Path) -> dict[str, Any]:
    path = web_dir / CONTROL_FILE
    if not path.is_file():
        return {"paused": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"paused": False}


def bench_paused(web_dir: Path) -> bool:
    return bool(read_bench_control(web_dir).get("paused"))


def set_bench_paused(web_dir: Path, paused: bool) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "paused": bool(paused),
        "updated_at": time.time(),
        "updated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    path = web_dir / CONTROL_FILE
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def clear_bench_control(web_dir: Path) -> None:
    set_bench_paused(web_dir, False)


class ChildPause:
    """SIGSTOP/SIGCONT ffmpeg / mp4_merge while user pause."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._frozen = False

    def set_proc(self, proc: subprocess.Popen | None) -> None:
        self._proc = proc

    def freeze(self) -> None:
        if self._proc and self._proc.poll() is None and not self._frozen:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._frozen = True
            except (ProcessLookupError, OSError):
                pass

    def thaw(self) -> None:
        if self._proc and self._frozen:
            try:
                os.kill(self._proc.pid, signal.SIGCONT)
            except (ProcessLookupError, OSError):
                pass
            self._frozen = False


def write_status_json(web_dir: Path, payload: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    path = web_dir / "status.json"
    tmp = path.with_suffix(".json.tmp")
    payload = {**payload, "updated_at_unix": time.time()}
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _tail_text(path: Path, max_bytes: int = 4096) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if len(raw) > max_bytes:
        raw = raw[-max_bytes:]
    text = raw.decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def bench_live_snapshot(web_dir: Path) -> dict[str, Any]:
    """Freshness + runner PID for dashboard (detect frozen status)."""
    web_dir = web_dir.resolve()
    status_path = web_dir / "status.json"
    age_s: float | None = None
    phase = "idle"
    activity = ""
    updated_at: str | None = None
    status_runner_pid: int | None = None
    st: dict[str, Any] = {}
    if status_path.is_file():
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                st = loaded
            phase = str(st.get("phase") or "idle")
            activity = str(st.get("activity") or "")
            updated_at = st.get("updated_at")
            if st.get("runner_pid") is not None:
                status_runner_pid = int(st["runner_pid"])
            ts = st.get("updated_at_unix")
            if ts is not None:
                age_s = max(0.0, time.time() - float(ts))
            else:
                age_s = max(0.0, time.time() - status_path.stat().st_mtime)
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            age_s = max(0.0, time.time() - status_path.stat().st_mtime)

    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False

    pid_path = web_dir / RUN_PID
    runner_pid: int | None = None
    runner_alive = False
    if pid_path.is_file():
        try:
            runner_pid = int(pid_path.read_text(encoding="utf-8").strip())
            runner_alive = _pid_alive(runner_pid)
        except (ValueError, OSError):
            runner_alive = False
    # Fallback: dying runner's finally can unlink pidfile after a restart spawned a new one.
    if not runner_alive and status_runner_pid is not None and _pid_alive(status_runner_pid):
        runner_pid = status_runner_pid
        runner_alive = True
        try:
            pid_path.write_text(str(runner_pid) + "\n", encoding="utf-8")
        except OSError:
            pass

    active_phases = frozenset({"staging", "ffmpeg", "mp4_merge", "publish", "restarting"})
    is_active = phase in active_phases
    paused = bool(read_bench_control(web_dir).get("paused"))
    # Fresh status updates mean the runner is fine even if pidfile is briefly missing.
    stale = (
        is_active
        and not paused
        and (
            (age_s is not None and age_s > 8.0)
            or (age_s is None and not runner_alive)
        )
    )
    log_path = web_dir / RUN_LOG

    return {
        "phase": phase,
        "activity": activity,
        "updated_at": updated_at,
        "status_age_s": round(age_s, 1) if age_s is not None else None,
        "runner_pid": runner_pid,
        "runner_alive": runner_alive,
        "is_active": is_active,
        "stale": stale,
        "paused": paused,
        "log_tail": _tail_text(log_path) if log_path.is_file() else "",
        "server_time_unix": time.time(),
    }


def _clean_dir_tree(d: Path) -> tuple[int, int]:
    removed = 0
    freed = 0
    if not d.is_dir():
        return removed, freed
    for p in list(d.iterdir()):
        if p.is_file() or p.is_symlink():
            try:
                freed += p.stat().st_size
            except OSError:
                pass
            p.unlink(missing_ok=True)
            removed += 1
        elif p.is_dir():
            shutil_rmtree(p)
            removed += 1
    return removed, freed


def clean_bench_dirs(
    stage_dir: Path,
    merge_dir: Path,
    publish_dir: Path | None = None,
) -> dict[str, Any]:
    """Remove staged clips, internal merge scratch, and published mp4 on media."""
    stage_dir = stage_dir.resolve()
    merge_dir = merge_dir.resolve()
    publish_dir = (publish_dir or merge_dir).resolve()
    removed = 0
    freed = 0
    for d in (stage_dir, merge_dir, publish_dir):
        r, f = _clean_dir_tree(d)
        removed += r
        freed += f
    for base in {
        stage_dir,
        merge_dir,
        publish_dir,
        stage_dir.parent,
        merge_dir.parent,
        publish_dir.parent,
    }:
        if not base.is_dir():
            continue
        for p in base.rglob("*.partial"):
            try:
                freed += p.stat().st_size
            except OSError:
                pass
            p.unlink(missing_ok=True)
            removed += 1
    return {
        "removed_entries": removed,
        "freed_bytes": freed,
        "stage_dir": str(stage_dir),
        "merge_dir": str(merge_dir),
        "publish_dir": str(publish_dir),
        "out_dir": str(publish_dir),
        "work_dir": str(merge_dir.parent),
    }


def clean_work_dir(work_dir: Path) -> dict[str, Any]:
    work_dir = work_dir.resolve()
    od = work_dir / "out"
    return clean_bench_dirs(work_dir / "staged", od, od)


def shutil_rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def stop_bench_runner(web_dir: Path, *, grace_s: float = 3.0) -> dict[str, Any]:
    pid_path = web_dir / RUN_PID
    if not pid_path.is_file():
        return {"stopped": False, "reason": "no_pid_file"}
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        pid_path.unlink(missing_ok=True)
        return {"stopped": False, "reason": "invalid_pid_file"}

    def _signal(sig: int) -> None:
        # SIGSTOP'd children (dashboard pause) ignore TERM until CONT.
        for s in (signal.SIGCONT, sig):
            try:
                os.killpg(pid, s)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, s)
                except (ProcessLookupError, OSError):
                    pass
            name = {
                signal.SIGCONT: "CONT",
                signal.SIGTERM: "TERM",
                signal.SIGKILL: "KILL",
            }.get(s, str(int(s)))
            subprocess.run(
                ["pkill", f"-{name}", "-P", str(pid)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    _signal(signal.SIGTERM)
    deadline = time.time() + grace_s
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pid_path.unlink(missing_ok=True)
            return {"stopped": True, "pid": pid, "signal": "SIGTERM"}
        time.sleep(0.15)
    _signal(signal.SIGKILL)
    pid_path.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid, "signal": "SIGKILL"}


def load_launch_config(web_dir: Path) -> dict[str, Any]:
    launch_path = web_dir / LAUNCH_FILE
    if launch_path.is_file():
        try:
            data = json.loads(launch_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                enriched = enrich_launch_config(data)
                if not data.get("merge_dir") or not data.get("publish_dir"):
                    save_launch_config(web_dir, {**data, **enriched})
                return enriched
        except (json.JSONDecodeError, OSError):
            pass
    status_path = web_dir / "status.json"
    if status_path.is_file():
        try:
            st = json.loads(status_path.read_text(encoding="utf-8"))
            return enrich_launch_config({
                "mount": st.get("sd_mount") or DEFAULT_MOUNT,
                "camera": st.get("camera", "Front"),
                "run": st.get("run", 1),
                "limit": 0,
                "keep_outputs": True,
                "first": st.get("first", "ffmpeg"),
                "restage_each": bool(st.get("restage_each")),
                "stage_dir": st.get("stage_dir"),
                "out_dir": st.get("out_dir"),
                "work_dir": st.get("work_dir"),
            })
        except (json.JSONDecodeError, OSError):
            pass
    return enrich_launch_config({
        "mount": DEFAULT_MOUNT,
        "camera": "Front",
        "run": 1,
        "limit": 0,
        "keep_outputs": True,
        "first": "ffmpeg",
        "restage_each": False,
    })


def save_launch_config(web_dir: Path, launch: dict[str, Any]) -> None:
    web_dir.mkdir(parents=True, exist_ok=True)
    (web_dir / LAUNCH_FILE).write_text(
        json.dumps(launch, indent=2) + "\n",
        encoding="utf-8",
    )


def spawn_bench(launch: dict[str, Any], *, web_dir: Path) -> dict[str, Any]:
    web_dir.mkdir(parents=True, exist_ok=True)
    log_path = web_dir / RUN_LOG
    cmd = [
        sys.executable,
        str(BENCH_SCRIPT),
        "--mount",
        str(launch.get("mount", DEFAULT_MOUNT)),
        "--camera",
        str(launch.get("camera", "Front")),
        "--run",
        str(int(launch.get("run", 1))),
    ]
    limit = int(launch.get("limit") or 0)
    if limit > 0:
        cmd.extend(["--limit", str(limit)])
    if launch.get("keep_outputs", True):
        cmd.append("--keep-outputs")
    else:
        cmd.append("--no-keep-outputs")
    first = str(launch.get("first") or "ffmpeg")
    if first not in ("ffmpeg", "mp4_merge"):
        first = "ffmpeg"
    cmd.extend(["--first", first])
    if launch.get("restage_each"):
        cmd.append("--restage-each")
    else:
        cmd.append("--no-restage-each")
    dirs = resolve_bench_dirs(from_launch=launch)
    launch = dict(launch)
    launch["stage_dir"] = str(dirs.stage_dir)
    launch["merge_dir"] = str(dirs.merge_dir)
    launch["publish_dir"] = str(dirs.publish_dir)
    launch["out_dir"] = str(dirs.publish_dir)
    launch["work_dir"] = str(dirs.work_dir)
    save_launch_config(web_dir, launch)
    cmd.extend(
        [
            "--bench-dir",
            str(launch.get("bench_dir") or OUTPUT_BENCH_DIR),
            "--stage-dir",
            str(dirs.stage_dir),
            "--merge-dir",
            str(dirs.merge_dir),
            "--publish-dir",
            str(dirs.publish_dir),
        ]
    )
    env = os.environ.copy()
    if under_kingston_data(dirs.publish_dir):
        env["AUTOPILOT_KINGSTON_RW"] = "1"
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n--- spawn {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    # Write pid immediately so dashboard doesn't race with the child's finally-unlink.
    (web_dir / RUN_PID).write_text(str(proc.pid) + "\n", encoding="utf-8")
    return {"pid": proc.pid, "cmd": cmd, "log": str(log_path)}


def normalize_first(value: Any) -> str:
    first = str(value or "ffmpeg")
    return first if first in ("ffmpeg", "mp4_merge") else "ffmpeg"


def normalize_restage_each(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def update_launch_settings(
    web_dir: Path,
    *,
    first: str | None = None,
    restage_each: bool | None = None,
) -> dict[str, Any]:
    launch = load_launch_config(web_dir)
    if first is not None:
        launch["first"] = normalize_first(first)
    if restage_each is not None:
        launch["restage_each"] = normalize_restage_each(restage_each)
    else:
        launch["restage_each"] = normalize_restage_each(launch.get("restage_each"))
    save_launch_config(web_dir, launch)
    return launch


def restart_bench(
    *,
    web_dir: Path,
    bench_dir: Path,
    work_dir: Path | None = None,
    first: str | None = None,
    restage_each: bool | None = None,
) -> dict[str, Any]:
    web_dir = web_dir.resolve()
    bench_dir = bench_dir.resolve()
    launch = load_launch_config(web_dir)
    # Clean the same paths spawn will use (launch.json), not a stale default.
    if work_dir is not None:
        dirs = resolve_bench_dirs(work_dir=work_dir)
    else:
        dirs = resolve_bench_dirs(from_launch=launch)

    clear_bench_control(web_dir)
    stop = stop_bench_runner(web_dir)
    clean = clean_bench_dirs(dirs.stage_dir, dirs.merge_dir, dirs.publish_dir)
    launch["bench_dir"] = str(bench_dir)
    launch["stage_dir"] = str(dirs.stage_dir)
    launch["merge_dir"] = str(dirs.merge_dir)
    launch["publish_dir"] = str(dirs.publish_dir)
    launch["out_dir"] = str(dirs.publish_dir)
    launch["work_dir"] = str(dirs.work_dir)
    if first is not None:
        launch["first"] = normalize_first(first)
    else:
        launch["first"] = normalize_first(launch.get("first"))
    if restage_each is not None:
        launch["restage_each"] = normalize_restage_each(restage_each)
    else:
        launch["restage_each"] = normalize_restage_each(launch.get("restage_each"))
    save_launch_config(web_dir, launch)

    write_status_json(
        web_dir,
        {
            "phase": "restarting",
            "run": launch.get("run", 1),
            "camera": launch.get("camera", "Front"),
            "message": "очистка work и новый прогон",
            "restart": {"stop": stop, "clean": clean},
        },
    )

    spawned = spawn_bench(launch, web_dir=web_dir)
    return {
        "ok": True,
        "launch": launch,
        "stop": stop,
        "clean": clean,
        "spawn": spawned,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--web-dir", type=Path, default=ROOT / "Output" / "Bench")
    ap.add_argument("--bench-dir", type=Path, default=OUTPUT_BENCH_DIR)
    ap.add_argument("--work-dir", type=Path, default=None)
    ap.add_argument("--clean-only", action="store_true")
    ap.add_argument("--stop-only", action="store_true")
    ap.add_argument("--restart", action="store_true")
    args = ap.parse_args()

    dirs = resolve_bench_dirs(
        work_dir=args.work_dir,
        from_launch=load_launch_config(args.web_dir),
    )
    if args.clean_only:
        print(
            json.dumps(
                clean_bench_dirs(dirs.stage_dir, dirs.merge_dir, dirs.publish_dir),
                indent=2,
            )
        )
        return 0
    if args.stop_only:
        print(json.dumps(stop_bench_runner(args.web_dir), indent=2))
        return 0
    if args.restart:
        print(json.dumps(restart_bench(
            web_dir=args.web_dir,
            bench_dir=args.bench_dir,
            work_dir=args.work_dir,
        ), indent=2))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())