"""Kingston XS2000 data volumes (K-DATA, K-DATA-2) — Spotlight off, then read-only."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

KINGSTON_VOLUMES: tuple[tuple[str, Path], ...] = (
    ("K-DATA", Path("/Volumes/K-DATA")),
    ("K-DATA-2", Path("/Volumes/K-DATA-2")),
)

# Set AUTOPILOT_KINGSTON_RW=1 to allow writes (tests / deliberate override).
WRITES_ALLOWED = os.environ.get("AUTOPILOT_KINGSTON_RW", "").strip() == "1"

# If diskutil mount fails: unmount, then mount again, this many times.
REMOUNT_ATTEMPTS = 10

SPOTLIGHT_STORE = ".Spotlight-V100"
NEVER_INDEX_NAME = ".metadata_never_index"


def under_kingston_data(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    for _name, vol in KINGSTON_VOLUMES:
        if not vol.is_dir():
            continue
        try:
            resolved.relative_to(vol.resolve())
            return True
        except ValueError:
            continue
    return False


def kingston_writes_allowed() -> bool:
    if WRITES_ALLOWED:
        return True
    return os.environ.get("AUTOPILOT_KINGSTON_RW", "").strip() == "1"


def guard_no_kingston_write(path: Path, *, what: str = "write") -> None:
    if kingston_writes_allowed() or not under_kingston_data(path):
        return
    print(
        f"Отказ: {what} на {path} — тома Kingston в режиме только чтение. "
        "См. scripts/mount_kingston_readonly.sh. Для отладки: AUTOPILOT_KINGSTON_RW=1",
        file=sys.stderr,
    )
    raise SystemExit(1)


def _diskutil_info(mount_point: Path) -> str:
    try:
        return subprocess.check_output(
            ["diskutil", "info", str(mount_point)],
            text=True,
            stderr=subprocess.STDOUT,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
        return ""


def volume_is_readonly(mount_point: Path) -> bool | None:
    """True/False if mounted; None if not mounted.

    Media Read-Only is the hardware lock (usually No). Volume Read-Only is the
    mount flag set by ``diskutil mount readOnly``.
    """
    if not mount_point.is_dir() or not os.path.ismount(mount_point):
        return None
    try:
        mount_out = subprocess.check_output(["mount"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, OSError):
        mount_out = ""
    needle = f" on {mount_point} "
    for line in mount_out.splitlines():
        if needle in line:
            return "read-only" in line.split("(", 1)[-1]
    info = _diskutil_info(mount_point)
    vol_ro: bool | None = None
    for line in info.splitlines():
        line = line.strip()
        if line.startswith("Volume Read-Only:"):
            vol_ro = line.split(":", 1)[1].strip().startswith("Yes")
    if vol_ro is not None:
        return vol_ro
    return not os.access(mount_point, os.W_OK)


def _device_from_info(info: str) -> str | None:
    for line in info.splitlines():
        if "Device Identifier:" in line:
            ident = line.split(":", 1)[1].strip()
            return ident or None
    return None


def _diskutil_info_arg(arg: str) -> str:
    try:
        return subprocess.check_output(
            ["diskutil", "info", arg],
            text=True,
            stderr=subprocess.STDOUT,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return ""


def _device_identifier(mount_point: Path) -> str | None:
    return _device_from_info(_diskutil_info(mount_point))


def _volume_device(name: str, mount_point: Path) -> str | None:
    if mount_point.exists():
        dev = _device_identifier(mount_point)
        if dev:
            return dev
    return _device_from_info(_diskutil_info_arg(name))


def volume_is_available(mount_point: Path) -> bool:
    """Mounted and the root directory can be listed."""
    if not mount_point.is_dir() or not os.path.ismount(mount_point):
        return False
    try:
        with os.scandir(mount_point) as entries:
            next(entries, None)
    except OSError:
        return False
    return True


def _unmount_volume(mount_point: Path) -> None:
    subprocess.run(
        ["diskutil", "unmount", str(mount_point)],
        capture_output=True,
        text=True,
    )
    if mount_point.is_dir() and os.path.ismount(mount_point):
        subprocess.run(
            ["diskutil", "unmount", "force", str(mount_point)],
            capture_output=True,
            text=True,
        )


def _readonly_and_available(mount_point: Path, *, wait_s: float = 2.0) -> bool:
    deadline = time.monotonic() + wait_s
    while True:
        if volume_is_available(mount_point) and volume_is_readonly(mount_point):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _mount_once(dev: str, mount_point: Path, *, read_only: bool) -> tuple[bool, str]:
    cmd = ["diskutil", "mount", "readOnly", dev] if read_only else ["diskutil", "mount", dev]
    result = subprocess.run(cmd, capture_output=True, text=True)
    err = (result.stderr or result.stdout or "mount failed").strip()
    if read_only:
        if _readonly_and_available(mount_point):
            return True, ""
        if volume_is_available(mount_point) and volume_is_readonly(mount_point) is False:
            return False, err or "том смонтирован с записью"
        return False, err or "том недоступен после mount"
    deadline = time.monotonic() + 2.0
    while True:
        if volume_is_available(mount_point) and volume_is_readonly(mount_point) is False:
            return True, ""
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    if volume_is_available(mount_point) and volume_is_readonly(mount_point):
        return False, err or "том остался только для чтения"
    return False, err or "том недоступен после mount"


def _remount(
    mount_point: Path,
    *,
    read_only: bool,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    state = volume_is_readonly(mount_point)
    if read_only and state is True:
        return True, f"{mount_point.name}: уже только чтение"
    if not read_only and state is False and volume_is_available(mount_point):
        return True, f"{mount_point.name}: уже доступен для записи"

    dev = _volume_device(mount_point.name, mount_point)
    if not dev:
        if state is None:
            return True, f"{mount_point.name}: не смонтирован"
        return False, f"{mount_point.name}: не найден Device Identifier"

    def say(msg: str) -> None:
        if log:
            log(msg)

    mode = "read-only" if read_only else "read-write"
    if state is True and not read_only:
        say(f"{mount_point.name}: снимаю read-only ({dev})")
        _unmount_volume(mount_point)
        time.sleep(0.3)

    say(f"{mount_point.name}: перемонтирование {mode} ({dev})")
    ok, err = _mount_once(dev, mount_point, read_only=read_only)
    if ok:
        return True, f"{mount_point.name}: {mode} OK"

    last_err = err or "mount failed"
    for attempt in range(1, REMOUNT_ATTEMPTS + 1):
        say(
            f"{mount_point.name}: проверка — недоступен ({last_err}), "
            f"отключаю и подключаю снова ({attempt}/{REMOUNT_ATTEMPTS})"
        )
        _unmount_volume(mount_point)
        time.sleep(1.0)
        ok, err = _mount_once(dev, mount_point, read_only=read_only)
        if ok:
            return True, f"{mount_point.name}: {mode} OK (попытка {attempt})"
        if err:
            last_err = err
    return False, f"{mount_point.name}: {last_err}"


def remount_readonly(
    mount_point: Path,
    *,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    return _remount(mount_point, read_only=True, log=log)


def remount_readwrite(
    mount_point: Path,
    *,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    return _remount(mount_point, read_only=False, log=log)


def ensure_all_readwrite(
    *,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, list[str]]:
    lines: list[str] = []
    ok = True
    for name, path in KINGSTON_VOLUMES:
        if not path.is_dir() or not os.path.ismount(path):
            lines.append(f"{name}: не смонтирован")
            ok = False
            continue
        good, msg = remount_readwrite(path, log=log)
        lines.append(msg)
        ok = ok and good
    return ok, lines


def spotlight_status_is_on(text: str) -> bool:
    lowered = text.lower()
    if "disabled" in lowered:
        return False
    return "enabled" in lowered


def _mdutil_status(mount_point: Path) -> str:
    try:
        proc = subprocess.run(
            ["mdutil", "-s", str(mount_point)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout or "") + (proc.stderr or "")


def _spotlight_store(mount_point: Path) -> Path:
    return mount_point / SPOTLIGHT_STORE


def spotlight_is_quiesced(mount_point: Path) -> bool:
    """Indexing is off, the on-disk store is gone, and the never-index marker exists."""
    if not volume_is_available(mount_point):
        return False
    if _spotlight_store(mount_point).exists() or not (mount_point / NEVER_INDEX_NAME).is_file():
        return False
    return not spotlight_status_is_on(_mdutil_status(mount_point))


def _purge_spotlight_files(mount_point: Path) -> str | None:
    errors: list[str] = []
    for name in (SPOTLIGHT_STORE, "._.Spotlight-V100"):
        target = mount_point / name
        if not target.exists() and not target.is_symlink():
            continue
        try:
            if target.is_symlink() or not target.is_dir():
                target.unlink()
            else:
                shutil.rmtree(target)
        except OSError as exc:
            errors.append(f"{name}: {exc.strerror or exc}")
    return "; ".join(errors) if errors else None


def _write_never_index(mount_point: Path) -> str | None:
    try:
        (mount_point / NEVER_INDEX_NAME).touch(exist_ok=True)
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def _mdutil_off_user(paths: list[Path]) -> None:
    for path in paths:
        for args in (["-i", "off", str(path)], ["-d", str(path)], ["-X", str(path)]):
            try:
                subprocess.run(
                    ["mdutil", *args],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired):
                return


def _mdutil_off_admin(paths: list[Path]) -> tuple[bool, str]:
    parts: list[str] = []
    for path in paths:
        quoted = shlex.quote(str(path))
        parts.append(f"mdutil -i off {quoted} && mdutil -d {quoted} && mdutil -X {quoted}")
    script = " && ".join(parts)
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                "do shell script " + json.dumps(script) + " with administrator privileges",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or proc.stdout or "osascript failed").strip()


def disable_spotlight_for_copy(
    *,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, list[str]]:
    """Turn Spotlight off on mounted Kingston volumes and delete its on-disk store.

    Briefly remounts read-write when the never-index marker or store cleanup needs a write.
    Caller remounts read-only afterwards.
    """
    lines: list[str] = []
    pending: list[tuple[str, Path]] = []
    ok = True

    def say(msg: str) -> None:
        if log:
            log(msg)

    for name, path in KINGSTON_VOLUMES:
        if not volume_is_available(path):
            good, msg = _remount(path, read_only=False, log=log)
            if "не смонтирован" in msg:
                continue
            lines.append(msg)
            if not good or not volume_is_available(path):
                ok = False
                continue
        if spotlight_is_quiesced(path):
            lines.append(f"{name}: Spotlight уже выключен")
            continue
        if volume_is_readonly(path) is not False:
            good, msg = _remount(path, read_only=False, log=log)
            lines.append(msg)
            if not good:
                ok = False
                continue
        err = _write_never_index(path)
        if err:
            lines.append(f"{name}: не удалось создать .metadata_never_index ({err})")
            ok = False
            continue
        pending.append((name, path))

    if not pending:
        return ok, lines

    paths = [path for _, path in pending]
    _mdutil_off_user(paths)
    still_on = [path for path in paths if spotlight_status_is_on(_mdutil_status(path))]
    if still_on:
        say("Spotlight: нужен пароль администратора, чтобы выключить индексацию")
        admin_ok, admin_err = _mdutil_off_admin(still_on)
        if not admin_ok:
            lines.append(f"Spotlight: mdutil не выполнен ({admin_err})")
            ok = False

    for name, path in pending:
        err = _purge_spotlight_files(path)
        store_left = _spotlight_store(path).exists()
        if err or store_left:
            time.sleep(0.5)
            err = _purge_spotlight_files(path)
            store_left = _spotlight_store(path).exists()
        marker_ok = (path / NEVER_INDEX_NAME).is_file()
        if err or store_left or not marker_ok:
            detail = err or ("каталог индекса на месте" if store_left else "нет .metadata_never_index")
            lines.append(f"{name}: индекс Spotlight не удалён ({detail})")
            ok = False
            continue
        if spotlight_status_is_on(_mdutil_status(path)):
            lines.append(f"{name}: Spotlight всё ещё индексирует том")
            ok = False
            continue
        lines.append(f"{name}: Spotlight выключен, индекс с диска удалён")
    return ok, lines


def ensure_all_readonly(
    *,
    remount: bool = True,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, list[str]]:
    lines: list[str] = []
    ok = True
    if remount:
        sp_ok, sp_lines = disable_spotlight_for_copy(log=log)
        lines.extend(sp_lines)
        ok = sp_ok
    for name, path in KINGSTON_VOLUMES:
        if not path.is_dir() or not os.path.ismount(path):
            if not remount:
                lines.append(f"{name}: пропуск (не смонтирован)")
                continue
            good, msg = remount_readonly(path, log=log)
            lines.append(msg)
            ok = ok and good
            continue
        if remount:
            good, msg = remount_readonly(path, log=log)
            lines.append(msg)
            ok = ok and good
        else:
            ro = volume_is_readonly(path)
            if ro:
                lines.append(f"{name}: только чтение")
            else:
                lines.append(f"{name}: ДОСТУПНА ЗАПИСЬ — запустите mount_kingston_readonly.sh")
                ok = False
    return ok, lines


def kingston_readonly_startup() -> bool:
    """Первый шаг любого запуска offload: remount K-DATA / K-DATA-2 для ОС и скриптов."""
    print(
        "Kingston XS2000: выключаю Spotlight и перевожу K-DATA и K-DATA-2 в режим только чтения…",
        file=sys.stderr,
        flush=True,
    )

    def log(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    ok, lines = ensure_all_readonly(remount=True, log=log)
    for line in lines:
        print(line, file=sys.stderr, flush=True)
    if not ok:
        print(
            "Предупреждение: Spotlight или read-only не на всех томах.",
            file=sys.stderr,
            flush=True,
        )
    return ok


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--remount",
        action="store_true",
        help="diskutil mount readOnly for each mounted volume",
    )
    ap.add_argument("--check", action="store_true", help="only report status")
    args = ap.parse_args()
    if not args.remount and not args.check:
        args.remount = True

    def log(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    ok, lines = ensure_all_readonly(remount=args.remount, log=log if args.remount else None)
    for line in lines:
        print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())