"""Watch must treat a cleaned pass dir as success, not a crash loop."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))

from autopilot.runner import PassRunnerError, spawn_worker, watch_pass  # noqa: E402


def test_watch_exits_when_pass_dir_gone(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "no-such-pass"

    def fake_pass_dir(_pass_id: str) -> Path:
        return missing

    monkeypatch.setattr("autopilot.runner.pass_dir_for", fake_pass_dir)
    monkeypatch.setattr("autopilot.supervise.bootout_watch_agent", lambda: None)
    assert watch_pass("gone", interval_s=0.01) == 0


def test_spawn_without_manifest_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("autopilot.runner.pass_dir_for", lambda _pid: tmp_path)
    monkeypatch.setattr("autopilot.runner.find_running_worker_pass", lambda: None)
    try:
        spawn_worker("x")
        raise AssertionError("expected PassRunnerError")
    except PassRunnerError as exc:
        assert "manifest" in str(exc).lower()
