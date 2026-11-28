"""Offline unit tests for Cairn stdlib background DaemonManager."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cairn.cli.main import _format_web_access_lines
from cairn.live.daemon import (
    DEFAULT_WEB_HOST,
    DaemonError,
    DaemonManager,
    DaemonTarget,
    _parse_ifconfig_lan_ips,
    _parse_ip_addr_lan_ips,
    detect_lan_ips,
    extract_web_bind_from_argv,
    format_lan_web_urls,
    format_uptime,
    format_web_url,
    is_usable_lan_ipv4,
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


def test_lan_ip_detection_and_url_formatting(tmp_path: Path) -> None:
    # Default bind host allows LAN access
    assert DEFAULT_WEB_HOST == "0.0.0.0"
    cmd_default = DaemonManager.build_command(target=DaemonTarget.ALL)
    assert "--host" in cmd_default
    assert cmd_default[cmd_default.index("--host") + 1] == "0.0.0.0"
    assert extract_web_bind_from_argv(cmd_default) == ("0.0.0.0", 8787)
    assert extract_web_bind_from_argv(["cairn", "bot"]) is None

    mgr = _make_manager(tmp_path)
    plist = mgr.build_launchd_plist(target=DaemonTarget.ALL, cairn_home=tmp_path)
    assert extract_web_bind_from_argv(plist["ProgramArguments"]) == ("0.0.0.0", 8787)

    # Usable LAN IPv4 filtering (must exclude loopback, link-local, and proxy fake-IP 198.18.0.0/15)
    assert is_usable_lan_ipv4("192.168.1.10") is True
    assert is_usable_lan_ipv4("10.0.0.25") is True
    assert is_usable_lan_ipv4("172.16.5.8") is True
    assert is_usable_lan_ipv4("127.0.0.1") is False
    assert is_usable_lan_ipv4("0.0.0.0") is False
    assert is_usable_lan_ipv4("169.254.12.34") is False
    assert is_usable_lan_ipv4("198.18.0.1") is False
    assert is_usable_lan_ipv4("198.19.255.1") is False
    assert is_usable_lan_ipv4("not-an-ip") is False

    # macOS ifconfig parsing skips lo0, utun1024 (fake-IP TUN), bridge0, awdl0
    macos_ifconfig = """\
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.10 netmask 0xffffff00 broadcast 192.168.1.255
en1: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.5 netmask 0xffffff00 broadcast 192.168.1.255
bridge0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.64.1 netmask 0xffffff00 broadcast 192.168.64.255
utun1024: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1500
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xfffffffc
"""
    assert _parse_ifconfig_lan_ips(macos_ifconfig) == ["192.168.1.10", "192.168.1.5"]

    # Linux `ip -4 -o addr show` parsing
    linux_ip = """\
1: lo    inet 127.0.0.1/8 scope host lo
2: eth0    inet 10.10.0.42/24 brd 10.10.0.255 scope global eth0
3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
4: wlan0    inet 192.168.31.88/24 brd 192.168.31.255 scope global dynamic wlan0
5: tun0    inet 198.18.0.1/15 scope global tun0
"""
    assert _parse_ip_addr_lan_ips(linux_ip) == ["10.10.0.42", "192.168.31.88"]

    # Primary IP ordering & fake-IP primary rejection
    def _fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=macos_ifconfig, stderr="")

    assert detect_lan_ips(runner=_fake_runner, primary_ip="192.168.1.5") == ["192.168.1.5", "192.168.1.10"]
    assert detect_lan_ips(runner=_fake_runner, primary_ip="198.18.0.1") == ["192.168.1.10", "192.168.1.5"]

    # LAN URL formatting across bind modes
    assert format_lan_web_urls("0.0.0.0", 8787, lan_ips=["192.168.1.10", "192.168.1.5"]) == [
        "http://192.168.1.10:8787",
        "http://192.168.1.5:8787",
    ]
    assert format_lan_web_urls("127.0.0.1", 8787, lan_ips=["192.168.1.10"]) == []
    assert format_lan_web_urls("localhost", 8787, lan_ips=["192.168.1.10"]) == []
    assert format_lan_web_urls("192.168.1.10", 9000) == ["http://192.168.1.10:9000"]

    # CLI banner lines include both 127.0.0.1 and LAN URLs when bound to 0.0.0.0
    lines_lan = _format_web_access_lines("0.0.0.0", 8787, lan_ips=["192.168.1.10"])
    joined_lan = "\n".join(lines_lan)
    assert "http://127.0.0.1:8787" in joined_lan
    assert "http://192.168.1.10:8787" in joined_lan

    # Loopback-only mode clearly states LAN is disabled
    lines_local = _format_web_access_lines("127.0.0.1", 8787, lan_ips=["192.168.1.10"])
    joined_local = "\n".join(lines_local)
    assert "http://127.0.0.1:8787" in joined_local
    assert "http://192.168.1.10:8787" not in joined_local
    assert "--host 0.0.0.0" in joined_local

    # write_web_runtime stores lan_url / lan_urls
    data_dir = tmp_path / "web_meta"
    write_web_runtime(data_dir, pid=os.getpid(), host="192.168.1.10", port=8787)
    meta = read_web_runtime(data_dir)
    assert meta is not None
    assert meta["lan_url"] == "http://192.168.1.10:8787"
    assert meta["lan_urls"] == ["http://192.168.1.10:8787"]
