"""Lightweight stdlib background daemon manager for Cairn CLI (`start`, `stop`, `restart`, `status`, `logs`).

Design principles:
- Zero third-party dependencies (stdlib `subprocess`, `signal`, `os`, `json`, `time`).
- Spawns `sys.executable -m cairn.cli.main ...` directly with `start_new_session=True`
  so the tracked PID is the exact Cairn Python process (never an outer `uv` wrapper).
- Persists state atomically (`.tmp` + `os.replace`) into `<data_dir>/daemon.json`.
- Protects against stale PIDs, zombie processes, and PID reuse via `ps` verification.
- Verifies startup health so immediate crashes surface recent log output right away.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


class DaemonTarget(str, Enum):
    MONITOR = "monitor"
    BOT = "bot"


class DaemonError(RuntimeError):
    """Raised when a daemon lifecycle operation fails."""


@dataclass(frozen=True)
class DaemonState:
    pid: int
    target: str
    mode: str
    argv: list[str]
    cwd: str
    log_file: str
    started_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DaemonState:
        return cls(
            pid=int(data["pid"]),
            target=str(data.get("target", DaemonTarget.MONITOR.value)),
            mode=str(data.get("mode", "signal_only")),
            argv=[str(x) for x in data.get("argv", [])],
            cwd=str(data.get("cwd", "")),
            log_file=str(data.get("log_file", "")),
            started_at=str(data.get("started_at", "")),
        )


@dataclass(frozen=True)
class DaemonStatus:
    running: bool
    state: DaemonState | None
    stale_cleaned: bool = False
    uptime_seconds: float | None = None


def format_uptime(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


class DaemonManager:
    """Manages a single detached background Cairn process (monitor or bot)."""

    def __init__(
        self,
        *,
        state_file: Path,
        log_file: Path,
        work_dir: Path | None = None,
        max_log_bytes: int = 20 * 1024 * 1024,
        cmd_marker: str = "cairn.cli.main",
    ) -> None:
        self.state_file = state_file.resolve()
        self.log_file = log_file.resolve()
        self.work_dir = (work_dir or Path.cwd()).resolve()
        self.max_log_bytes = max_log_bytes
        self.cmd_marker = cmd_marker

    @staticmethod
    def build_command(
        *,
        target: DaemonTarget,
        mode: str = "signal_only",
        universe_file: Path = Path("config/universe.yaml"),
        strategies_file: Path = Path("config/strategies.yaml"),
    ) -> list[str]:
        base = [sys.executable, "-m", "cairn.cli.main"]
        if target == DaemonTarget.BOT:
            return [*base, "bot"]
        return [
            *base,
            "monitor",
            "--mode",
            mode,
            "--universe-file",
            str(universe_file),
            "--strategies-file",
            str(strategies_file),
        ]

    def read_state(self) -> DaemonState | None:
        if not self.state_file.exists():
            return None
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or "pid" not in raw:
                return None
            return DaemonState.from_dict(raw)
        except Exception:
            return None

    def _write_state(self, state: DaemonState) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _remove_state(self) -> None:
        try:
            self.state_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _rotate_log_if_needed(self) -> None:
        if self.max_log_bytes <= 0 or not self.log_file.exists():
            return
        try:
            if self.log_file.stat().st_size >= self.max_log_bytes:
                backup = self.log_file.with_name(f"{self.log_file.name}.1")
                os.replace(self.log_file, backup)
        except OSError:
            pass

    def is_pid_running(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OSError:
            return False

        # Guard against zombie processes and recycled PIDs on POSIX (macOS/Linux)
        try:
            res = subprocess.run(
                ["ps", "-p", str(pid), "-o", "stat=,command="],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if res.returncode != 0:
                return False
            line = res.stdout.strip()
            if not line:
                return False
            parts = line.split(None, 1)
            stat = parts[0]
            cmd = parts[1] if len(parts) > 1 else ""
            if stat.startswith("Z"):
                return False
            if self.cmd_marker and self.cmd_marker not in cmd:
                return False
        except FileNotFoundError:
            # Fallback if `ps` is unavailable
            return True
        except Exception:
            return True

        return True

    def status(self, *, clean_stale: bool = True) -> DaemonStatus:
        state = self.read_state()
        if state is None:
            return DaemonStatus(running=False, state=None)
        if not self.is_pid_running(state.pid):
            if clean_stale:
                self._remove_state()
            return DaemonStatus(running=False, state=None, stale_cleaned=clean_stale)

        uptime: float | None = None
        if state.started_at:
            try:
                dt = datetime.fromisoformat(state.started_at)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                uptime = max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
            except ValueError:
                uptime = None
        return DaemonStatus(running=True, state=state, uptime_seconds=uptime)

    def read_logs(self, lines: int = 50) -> list[str]:
        if not self.log_file.exists() or lines <= 0:
            return []
        try:
            with self.log_file.open("r", encoding="utf-8", errors="replace") as fp:
                return [line.rstrip("\r\n") for line in deque(fp, maxlen=lines)]
        except OSError:
            return []

    def start(
        self,
        argv: list[str],
        *,
        target: str,
        mode: str = "signal_only",
        startup_wait: float = 1.0,
    ) -> DaemonState:
        st = self.status(clean_stale=True)
        if st.running and st.state is not None:
            raise DaemonError(
                f"Cairn daemon 已在运行中 (PID={st.state.pid}, target={st.state.target})。"
                f"如需重启请运行 `cairn daemon restart`。"
            )

        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log_if_needed()

        now_str = datetime.now().astimezone().isoformat(timespec="seconds")
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"

        with self.log_file.open("a", encoding="utf-8") as log_fp:
            log_fp.write(f"\n=== Cairn daemon start ({now_str}) target={target} mode={mode} ===\n")
            log_fp.flush()
            proc = subprocess.Popen(
                argv,
                cwd=str(self.work_dir),
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )

        # Poll briefly to catch immediate startup failures (bad config, missing env, import error)
        deadline = time.monotonic() + max(0.0, startup_wait)
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                tail = "\n".join(self.read_logs(lines=20))
                raise DaemonError(
                    f"Cairn daemon 启动失败，进程立即退出 (exit_code={rc})。\n"
                    f"日志路径: {self.log_file}\n"
                    f"最近日志:\n{tail}"
                )
            time.sleep(0.1)

        if proc.poll() is not None:
            tail = "\n".join(self.read_logs(lines=20))
            raise DaemonError(
                f"Cairn daemon 启动失败 (exit_code={proc.returncode})。\n"
                f"日志路径: {self.log_file}\n"
                f"最近日志:\n{tail}"
            )

        state = DaemonState(
            pid=proc.pid,
            target=target,
            mode=mode,
            argv=list(argv),
            cwd=str(self.work_dir),
            log_file=str(self.log_file),
            started_at=now_str,
        )
        self._write_state(state)
        return state

    def stop(self, *, timeout: float = 10.0, force: bool = False) -> DaemonState | None:
        st = self.status(clean_stale=True)
        if not st.running or st.state is None:
            return None

        state = st.state
        try:
            os.kill(state.pid, signal.SIGTERM)
        except ProcessLookupError:
            self._remove_state()
            return state

        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            if not self.is_pid_running(state.pid):
                self._remove_state()
                return state
            time.sleep(0.1)

        if not force:
            raise DaemonError(
                f"Cairn daemon (PID={state.pid}) 在 {timeout:.1f}s 内未响应 SIGTERM 退出，"
                f"可重试 `cairn daemon stop --force` 强制终止。"
            )

        try:
            os.kill(state.pid, signal.SIGKILL)
        except ProcessLookupError:
            self._remove_state()
            return state

        kill_deadline = time.monotonic() + 3.0
        while time.monotonic() < kill_deadline:
            if not self.is_pid_running(state.pid):
                self._remove_state()
                return state
            time.sleep(0.1)

        raise DaemonError(f"无法终止进程 PID={state.pid}，请手动检查系统进程。")

    def restart(
        self,
        argv: list[str] | None = None,
        *,
        target: str | None = None,
        mode: str | None = None,
        timeout: float = 10.0,
        force: bool = False,
        startup_wait: float = 1.0,
    ) -> tuple[DaemonState | None, DaemonState]:
        prev = self.read_state()
        stopped = self.stop(timeout=timeout, force=force)

        if argv is not None:
            next_argv = list(argv)
            next_target = target or (prev.target if prev else DaemonTarget.MONITOR.value)
            next_mode = mode or (prev.mode if prev else "signal_only")
        elif prev is not None and prev.argv:
            next_argv = list(prev.argv)
            next_target = target or prev.target
            next_mode = mode or prev.mode
        else:
            eff_target = DaemonTarget(target) if target else DaemonTarget.MONITOR
            eff_mode = mode or "signal_only"
            next_argv = self.build_command(target=eff_target, mode=eff_mode)
            next_target = eff_target.value
            next_mode = eff_mode

        started = self.start(
            next_argv,
            target=next_target,
            mode=next_mode,
            startup_wait=startup_wait,
        )
        return stopped, started
