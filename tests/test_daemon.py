"""Offline unit tests for Cairn stdlib background DaemonManager."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from cairn.live.daemon import (
    DaemonError,
    DaemonManager,
    DaemonTarget,
    format_uptime,
    format_web_url,
    read_web_runtime,
    remove_web_runtime,
    write_web_runtime,
)

_SLEEP_SCRIPT = (
    "import signal, sys, time; "
    "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
    "print('DAEMON_READY', flush=True); "
    "time.sleep(60)"
)

_IGNORE_TERM_SCRIPT = (
    "import signal, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('IGNORING_TERM', flush=True); "
    "time.sleep(60)"
)

_CRASH_SCRIPT = "import sys; print('BOOM_FATAL_ERR', flush=True); sys.exit(2)"


def _make_manager(tmp_path: Path, **kwargs) -> DaemonManager:
    return DaemonManager(
        state_file=tmp_path / "data" / "daemon.json",
        log_file=tmp_path / "logs" / "cairn-daemon.log",
        work_dir=tmp_path,
        cmd_marker="DAEMON_READY",
        **kwargs,
    )


def test_daemon_start_status_restart_stop_lifecycle(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    argv = [sys.executable, "-c", _SLEEP_SCRIPT]

    # Initially stopped
    st0 = mgr.status()
    assert not st0.running and st0.state is None

    # Start
    state1 = mgr.start(argv, target="bot", mode="signal_only", startup_wait=0.4)
    try:
        assert state1.pid > 0
        assert mgr.state_file.exists()

        st1 = mgr.status()
        assert st1.running and st1.state is not None
        assert st1.state.pid == state1.pid
        assert st1.uptime_seconds is not None and st1.uptime_seconds >= 0.0

        # Duplicate start must fail cleanly
        with pytest.raises(DaemonError, match="已在运行中"):
            mgr.start(argv, target="bot", mode="signal_only", startup_wait=0.2)

        # Restart without explicit args preserves previous argv/target and spawns new PID
        stopped, state2 = mgr.restart(timeout=5.0, startup_wait=0.4)
        assert stopped is not None and stopped.pid == state1.pid
        assert state2.pid != state1.pid
        assert state2.target == "bot"
        assert not mgr.is_pid_running(state1.pid)
        assert mgr.is_pid_running(state2.pid)

        # Logs captured
        logs = mgr.read_logs(lines=20)
        assert any("DAEMON_READY" in line for line in logs)

        # Graceful stop via SIGTERM
        stopped2 = mgr.stop(timeout=5.0)
        assert stopped2 is not None and stopped2.pid == state2.pid
        assert not mgr.state_file.exists()
        assert not mgr.status().running
        # Idempotent second stop returns None
        assert mgr.stop(timeout=2.0) is None
    finally:
        # Guarantee cleanup even if an assertion fails
        try:
            mgr.stop(timeout=2.0, force=True)
        except DaemonError:
            pass


def test_daemon_immediate_crash_reports_log_tail(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    with pytest.raises(DaemonError) as exc_info:
        mgr.start([sys.executable, "-c", _CRASH_SCRIPT], target="monitor", startup_wait=0.6)
    msg = str(exc_info.value)
    assert "BOOM_FATAL_ERR" in msg
    assert not mgr.state_file.exists()


def test_daemon_stale_pid_auto_cleanup(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path)
    mgr.state_file.parent.mkdir(parents=True, exist_ok=True)
    mgr.state_file.write_text(
        json.dumps(
            {
                "pid": 999999,
                "target": "monitor",
                "mode": "signal_only",
                "argv": [],
                "cwd": str(tmp_path),
                "log_file": str(mgr.log_file),
                "started_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    st = mgr.status(clean_stale=True)
    assert not st.running
    assert st.stale_cleaned is True
    assert not mgr.state_file.exists()


def test_daemon_force_stop_when_sigterm_ignored(tmp_path: Path) -> None:
    mgr = DaemonManager(
        state_file=tmp_path / "data" / "daemon.json",
        log_file=tmp_path / "logs" / "cairn-daemon.log",
        work_dir=tmp_path,
        cmd_marker="IGNORING_TERM",
    )
    argv = [sys.executable, "-c", _IGNORE_TERM_SCRIPT]
    state = mgr.start(argv, target="monitor", startup_wait=0.4)
    try:
        with pytest.raises(DaemonError, match="--force"):
            mgr.stop(timeout=0.4, force=False)
        assert mgr.is_pid_running(state.pid)

        killed = mgr.stop(timeout=0.3, force=True)
        assert killed is not None and killed.pid == state.pid
        assert not mgr.is_pid_running(state.pid)
        assert not mgr.state_file.exists()
    finally:
        try:
            mgr.stop(timeout=0.3, force=True)
        except DaemonError:
            pass


def test_daemon_log_rotation_and_build_command_and_uptime(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path, max_log_bytes=64)
    mgr.log_file.parent.mkdir(parents=True, exist_ok=True)
    mgr.log_file.write_text("X" * 128, encoding="utf-8")

    state = mgr.start([sys.executable, "-c", _SLEEP_SCRIPT], target="bot", startup_wait=0.3)
    try:
        backup = mgr.log_file.with_name(f"{mgr.log_file.name}.1")
        assert backup.exists()
        assert backup.read_text(encoding="utf-8") == "X" * 128
    finally:
        mgr.stop(timeout=3.0, force=True)

    cmd_bot = DaemonManager.build_command(target=DaemonTarget.BOT)
    assert cmd_bot[-2:] == ["cairn.cli.main", "bot"]
    cmd_mon = DaemonManager.build_command(target=DaemonTarget.MONITOR, mode="signal_only")
    assert "monitor" in cmd_mon and "--mode" in cmd_mon and "signal_only" in cmd_mon
    cmd_web = DaemonManager.build_command(target=DaemonTarget.WEB, host="127.0.0.1", port=9001)
    assert "web" in cmd_web and "--no-open" in cmd_web and "9001" in cmd_web and "--auto-monitor" not in cmd_web
    cmd_all = DaemonManager.build_command(target=DaemonTarget.ALL, mode="signal_only", host="0.0.0.0", port=8787)
    assert "web" in cmd_all and "--auto-monitor" in cmd_all and "8787" in cmd_all

    assert format_web_url("127.0.0.1", 8787) == "http://127.0.0.1:8787"
    assert format_web_url("0.0.0.0", 9000) == "http://127.0.0.1:9000"

    assert format_uptime(None) == "-"
    assert format_uptime(45) == "45s"
    assert format_uptime(125) == "2m 5s"
    assert format_uptime(3665) == "1h 1m 5s"
    assert format_uptime(90061) == "1d 1h 1m"


def test_web_runtime_metadata_and_stale_cleanup(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    # Live PID (current test process)
    write_web_runtime(data_dir, pid=os.getpid(), host="127.0.0.1", port=8787)
    info = read_web_runtime(data_dir)
    assert info is not None
    assert info["url"] == "http://127.0.0.1:8787"
    assert info["api_docs_url"] == "http://127.0.0.1:8787/api/docs"

    # Guarded removal with mismatched PID keeps file
    remove_web_runtime(data_dir, pid=os.getpid() + 1)
    assert read_web_runtime(data_dir) is not None
    remove_web_runtime(data_dir, pid=os.getpid())
    assert read_web_runtime(data_dir) is None

    # Stale dead PID auto-cleaned
    write_web_runtime(data_dir, pid=999999, host="127.0.0.1", port=8787)
    assert read_web_runtime(data_dir, clean_stale=True) is None
    assert not (data_dir / ".web.json").exists()
