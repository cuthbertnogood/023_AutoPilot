"""Пути томов и медиа-корня: paths.json + paths.local.json + env."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PATHS_FILE = _REPO_ROOT / "paths.json"
_PATHS_LOCAL = _REPO_ROOT / "paths.local.json"

_CACHE: dict[str, Any] | None = None


def repo_root() -> Path:
    return _REPO_ROOT


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, val in patch.items():
        if key.startswith("_"):
            continue
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val
    return base


def load_paths_config() -> dict[str, Any]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    data: dict[str, Any] = {}
    for path in (_PATHS_FILE, _PATHS_LOCAL):
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(raw, dict):
            _deep_merge(data, raw)
    _CACHE = data
    return data


def _media_block() -> dict[str, Any]:
    block = load_paths_config().get("media")
    return block if isinstance(block, dict) else {}


def sd_card_mount() -> str:
    env = os.environ.get("AUTOPILOT_SD_MOUNT", "").strip()
    if env:
        return env
    cfg = load_paths_config().get("sd_card_mount")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip()
    return "/Volumes/NO NAME"


def media_volume_mount() -> Path:
    env = os.environ.get("AUTOPILOT_MEDIA_VOLUME", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = _media_block().get("volume_mount")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip())
    return Path("/Volumes/kingston-cuthbert")


def media_root_subdir() -> str:
    env = os.environ.get("AUTOPILOT_MEDIA_SUBDIR", "").strip()
    if env:
        return env.strip("/") or "AutoPilot"
    cfg = _media_block().get("root_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "AutoPilot"


def bench_work_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH_WORK_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _media_block().get("bench_work_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench/work"


def configured_media_root() -> Path:
    """Каталог медиа-корня без проверки монтирования (volume + subdir)."""
    return media_volume_mount() / media_root_subdir()


def configured_bench_work_dir() -> Path:
    return configured_media_root() / Path(bench_work_subdir())


def _bench_block() -> dict[str, Any]:
    block = load_paths_config().get("bench")
    return block if isinstance(block, dict) else {}


def bench_cache_root() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH_CACHE_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = _bench_block().get("cache_root")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return Path.home() / "Library" / "Caches" / "023_AutoPilot"


def bench_stage_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH_STAGE_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench_block().get("stage_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench/work/staged"


def configured_bench_stage_dir() -> Path:
    """Internal stage cache path (no volume mount check)."""
    cfg = _bench_block().get("stage_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return bench_cache_root() / Path(bench_stage_subdir())


def bench_merge_out_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH_MERGE_OUT_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench_block().get("merge_out_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench/work/out"


def configured_bench_merge_out_dir() -> Path:
    """Internal merge workspace (ffmpeg / mp4_merge write here)."""
    cfg = _bench_block().get("merge_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return bench_cache_root() / Path(bench_merge_out_subdir())


def configured_bench_publish_dir() -> Path:
    """Archive for finished mp4 on external media (volume mount not checked here)."""
    cfg = _bench_block().get("publish_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    cfg = _bench_block().get("out_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return configured_bench_work_dir() / "out"


def configured_bench_out_dir() -> Path:
    """Alias: external publish dir (legacy name)."""
    return configured_bench_publish_dir()


def _bench2_block() -> dict[str, Any]:
    block = load_paths_config().get("bench2")
    return block if isinstance(block, dict) else {}


def bench2_work_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH2_WORK_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench2_block().get("bench_work_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench2/work"


def bench2_cache_root() -> Path:
    env = os.environ.get("AUTOPILOT_BENCH2_CACHE_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = _bench2_block().get("cache_root")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return bench_cache_root()


def bench2_share_stage_with_bench1() -> bool:
    env = os.environ.get("AUTOPILOT_BENCH2_SHARE_STAGE", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    cfg = _bench2_block().get("share_stage_with_bench1")
    if cfg is False:
        return False
    return True


def bench2_stage_subdir() -> str:
    if bench2_share_stage_with_bench1():
        return bench_stage_subdir()
    env = os.environ.get("AUTOPILOT_BENCH2_STAGE_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench2_block().get("stage_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench2/work/staged"


def configured_bench2_stage_dir() -> Path:
    cfg = _bench2_block().get("stage_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return bench2_cache_root() / Path(bench2_stage_subdir())


def bench2_merge_out_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH2_MERGE_OUT_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench2_block().get("merge_out_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench2/work/out"


def configured_bench2_merge_out_dir() -> Path:
    cfg = _bench2_block().get("merge_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return bench2_cache_root() / Path(bench2_merge_out_subdir())


def bench2_chunks_subdir() -> str:
    env = os.environ.get("AUTOPILOT_BENCH2_CHUNKS_SUBDIR", "").strip()
    if env:
        return env.strip("/")
    cfg = _bench2_block().get("chunks_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "bench2/work/chunks"


def configured_bench2_chunks_dir() -> Path:
    cfg = _bench2_block().get("chunks_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return configured_media_root() / Path(bench2_chunks_subdir())


def configured_bench2_publish_dir() -> Path:
    cfg = _bench2_block().get("publish_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return configured_media_root() / Path(bench2_work_subdir()) / "out"


def configured_bench2_work_dir() -> Path:
    return configured_media_root() / Path(bench2_work_subdir())


def paths_config_paths() -> tuple[Path, Path]:
    return _PATHS_FILE, _PATHS_LOCAL


def _autopilot_block() -> dict[str, Any]:
    block = load_paths_config().get("autopilot")
    return block if isinstance(block, dict) else {}


def autopilot_registry_clone() -> Path:
    env = os.environ.get("AUTOPILOT_REGISTRY_CLONE", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = _autopilot_block().get("registry_clone")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return Path.home() / "work" / "cursor" / "autopilot-clip-registry"


def autopilot_passes_subdir() -> str:
    cfg = _autopilot_block().get("passes_subdir")
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().strip("/")
    return "passes"


def configured_passes_dir() -> Path:
    return configured_media_root() / Path(autopilot_passes_subdir())


def autopilot_config_dir() -> Path:
    env = os.environ.get("AUTOPILOT_CONFIG_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = _autopilot_block().get("config_dir")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return Path.home() / ".config" / "023_AutoPilot"


def autopilot_legacy_probe_cache() -> Path:
    cfg = _autopilot_block().get("legacy_probe_cache")
    if isinstance(cfg, str) and cfg.strip():
        return Path(cfg.strip()).expanduser()
    return (
        Path.home()
        / "work"
        / "cursor"
        / "70mai_project"
        / "video"
        / "Output"
        / ".probe_cache.json"
    )


def autopilot_web_port() -> int:
    env = os.environ.get("AUTOPILOT_WEB_PORT", "").strip()
    if env.isdigit():
        return int(env)
    cfg = _autopilot_block().get("web_port")
    if isinstance(cfg, int) and cfg > 0:
        return cfg
    if isinstance(cfg, str) and cfg.strip().isdigit():
        return int(cfg.strip())
    return 8794


def require_media_root_mounted() -> Path:
    """Media root with mounted volume check."""
    mount = media_volume_mount()
    if not mount.is_dir():
        raise FileNotFoundError(f"Media volume not mounted: {mount}")
    root = configured_media_root()
    root.mkdir(parents=True, exist_ok=True)
    return root