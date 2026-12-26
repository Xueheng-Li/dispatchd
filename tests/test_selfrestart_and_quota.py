"""Tests for SelfRestart (exit 75 planned markers), watchdogs, and quota_wait parsing."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from dispatchd.quota_wait import detect, next_resume_timestamp, parse_reset
from dispatchd.selfrestart import (
    EXIT_CODE,
    LivenessWatchdog,
    SelfRestart,
    ShutdownWatchdog,
    parse_request_file,
    write_restart_request,
)


def _dummy_service(active: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        hold_schedule=False,
        planned_restart=False,
        tasks={},
        bus=SimpleNamespace(mark_dirty=lambda: None, close=lambda: None),
        active_count=lambda: active,
        _schedule=lambda: None,
    )


def test_selfrestart_hot_and_drain_modes_and_one_shot_marker(tmp_path: Path) -> None:
    assert EXIT_CODE == 75
    req_path = tmp_path / "dispatchd-restart-request"

    # Default hot restart file
    write_restart_request(req_path, "upgrade kernel")
    reason, wait_idle = parse_request_file(req_path)
    assert reason == "upgrade kernel" and wait_idle is False

    killed: list[bool] = []
    svc = _dummy_service(active=2)
    sr = SelfRestart({"default": svc}, path=req_path, hot_grace=0.0, kill=lambda: killed.append(True))
    assert sr.check(now=1000.0) is True
    assert killed == [True] and sr.marker.is_file()

    # Claim marker from simulated next process (different old_pid)
    raw = json.loads(sr.marker.read_text(encoding="utf-8"))
    raw["old_pid"] = 999999
    sr.marker.write_text(json.dumps(raw), encoding="utf-8")

    svc2 = _dummy_service(active=0)
    sr2 = SelfRestart({"default": svc2}, path=req_path)
    assert sr2.prepare_startup() is True
    assert svc2.planned_restart is True
    assert not sr2.marker.exists()

    # Second process must not reuse the marker
    svc3 = _dummy_service(active=0)
    sr3 = SelfRestart({"default": svc3}, path=req_path)
    assert sr3.prepare_startup() is False
    assert svc3.planned_restart is False

    # Drain mode waits until active == 0
    write_restart_request(req_path, "schema migration", wait_idle=True)
    reason_d, wait_d = parse_request_file(req_path)
    assert wait_d is True and "schema migration" in reason_d
    killed_d: list[bool] = []
    active_box = [1]
    svc_d = _dummy_service(active=1)
    svc_d.active_count = lambda: active_box[0]
    sr_d = SelfRestart({"default": svc_d}, path=req_path, grace=0.0, kill=lambda: killed_d.append(True))
    assert sr_d.check(now=2000.0) is False
    assert killed_d == []
    active_box[0] = 0
    assert sr_d.check(now=2001.0) is True
    assert killed_d == [True]


def test_shutdown_and_liveness_watchdogs() -> None:
    exits: list[int] = []
    sw = ShutdownWatchdog(deadline=0.05, code=lambda: 75, exit_fn=exits.append)
    sw.arm("test")
    assert sw.fired.wait(timeout=2.0)
    assert exits == [75]

    live_exits: list[int] = []
    lw = LivenessWatchdog(
        8420,
        interval=0.02,
        failures=2,
        probe=lambda _p, _t: False,
        exit_fn=live_exits.append,
    )
    lw.start()
    try:
        assert lw.fired.wait(timeout=2.0)
        assert live_exits == [1]
    finally:
        lw.stop()


def test_quota_wait_detection_and_reset_parsing() -> None:
    now = 1_760_000_000.0
    h_claude = detect(
        "You've hit your 5-hour limit. resets in 2 hours 30 minutes",
        provider="claude",
        now=now,
    )
    assert h_claude is not None
    assert h_claude.provider == "claude" and h_claude.window == "five_hour"
    assert h_claude.resets_at is not None and abs((h_claude.resets_at - now) - 9000.0) < 1.0

    h_codex = detect(
        None,
        errors=["usageLimitExceeded: try again in 45 minutes"],
        provider="codex",
        now=now,
    )
    assert h_codex is not None and h_codex.provider == "codex"
    assert h_codex.resets_at is not None and abs((h_codex.resets_at - now) - 2700.0) < 1.0

    h_gem = detect(
        None,
        errors=["RESOURCE_EXHAUSTED: quota will reset after 1h20m"],
        provider="gemini",
        now=now,
    )
    assert h_gem is not None and h_gem.provider == "gemini"
    assert h_gem.resets_at is not None and abs((h_gem.resets_at - now) - 4800.0) < 1.0

    # Long prose discussing RESOURCE_EXHAUSTED must NOT falsely trigger quota wait
    assert detect("I fixed the bug handling RESOURCE_EXHAUSTED errors across all adapters.", now=now) is None

    # Fallback backoff when reset timestamp cannot be parsed
    unknown = detect(None, errors=["RESOURCE_EXHAUSTED"], provider="gemini", now=now)
    assert unknown is not None and unknown.resets_at is None
    ts, src = next_resume_timestamp(unknown, count=0, now=now)
    assert src == "fallback" and ts > now + 1800

    # Relative reset helper sanity
    assert parse_reset("retry in 120s", now=now) == now + 120.0
