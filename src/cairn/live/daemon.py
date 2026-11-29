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

import ipaddress
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

DAEMON_LAUNCHD_LABEL = "com.cairn.daemon"
DEFAULT_WEB_HOST = "0.0.0.0"
DEFAULT_WEB_PORT = 8787
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BENCHMARK_NET = ipaddress.IPv4Network("198.18.0.0/15")  # RFC 2544 / proxy fake-IP TUN (Clash, Surge, mihomo)
_RFC1918_NETS = (
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
)
_SKIP_IFACE_PREFIXES = (
    "lo",
    "utun",
    "tun",
    "tap",
    "ppp",
    "gif",
    "stf",
    "awdl",
    "llw",
    "anpi",
    "bridge",
    "docker",
    "br-",
    "veth",
    "virbr",
    "vmnet",
    "vboxnet",
)
_DAEMON_LAUNCHD_PATH = "{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_launchd_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _resolve_cairn_cli_bin() -> list[str]:
    cairn_bin = shutil.which("cairn")
    if cairn_bin and Path(cairn_bin).is_file():
        return [str(Path(cairn_bin).resolve())]
    home_local = Path.home() / ".local" / "bin" / "cairn"
    if home_local.is_file():
        return [str(home_local.resolve())]
    return [sys.executable, "-m", "cairn.cli.main"]


class DaemonTarget(str, Enum):
    ALL = "all"
    WEB = "web"
    MONITOR = "monitor"
    BOT = "bot"


class DaemonError(RuntimeError):
    """Raised when a daemon lifecycle operation fails."""


def is_wildcard_host(host: str) -> bool:
    return host.strip() in _WILDCARD_HOSTS


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in _LOOPBACK_HOSTS


def is_usable_lan_ipv4(ip_str: str) -> bool:
    """Return True if `ip_str` is a routable non-loopback, non-link-local, non-fake-IP IPv4 address."""
    try:
        addr = ipaddress.IPv4Address(ip_str.strip())
    except ValueError:
        return False
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
        or addr in _BENCHMARK_NET
    ):
        return False
    return True


def _is_rfc1918(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in _RFC1918_NETS)


def _should_skip_interface(name: str) -> bool:
    lower = name.strip().lower()
    return any(lower.startswith(prefix) for prefix in _SKIP_IFACE_PREFIXES)


def _probe_primary_lan_ip() -> str | None:
    """Probe the OS routing table via non-sending UDP connect to find the primary LAN IPv4."""
    for target in (("192.168.1.1", 80), ("10.255.255.255", 1), ("172.16.0.1", 80), ("8.8.8.8", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.2)
                sock.connect(target)
                ip = sock.getsockname()[0]
                if is_usable_lan_ipv4(ip):
                    return ip
        except OSError:
            continue
    return None


def _parse_ifconfig_lan_ips(output: str) -> list[str]:
    """Extract usable LAN IPv4 addresses from macOS/BSD/Linux `ifconfig` output."""
    ips: list[str] = []
    cur_iface = ""
    cur_active = False
    for line in output.splitlines():
        if line and not line[0].isspace():
            header = line.split(":", 1)
            cur_iface = header[0].strip()
            flags_match = re.search(r"<([^>]+)>", line)
            flags = {f.strip().upper() for f in flags_match.group(1).split(",")} if flags_match else set()
            cur_active = (
                bool(cur_iface)
                and not _should_skip_interface(cur_iface)
                and "UP" in flags
                and "LOOPBACK" not in flags
                and "POINTOPOINT" not in flags
            )
            continue
        if not cur_active:
            continue
        m = re.search(r"\binet\s+(?:addr:)?(\d{1,3}(?:\.\d{1,3}){3})\b", line)
        if m and is_usable_lan_ipv4(m.group(1)):
            ip = m.group(1)
            if ip not in ips:
                ips.append(ip)
    return ips


def _parse_ip_addr_lan_ips(output: str) -> list[str]:
    """Extract usable LAN IPv4 addresses from Linux `ip -4 -o addr show` output."""
    ips: list[str] = []
    for line in output.splitlines():
        m = re.match(r"^\d+:\s+([^\s:@]+)(?:@\S+)?\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})/\d+", line.strip())
        if not m:
            continue
        iface, ip = m.group(1), m.group(2)
        if _should_skip_interface(iface):
            continue
        if is_usable_lan_ipv4(ip) and ip not in ips:
            ips.append(ip)
    return ips


def detect_lan_ips(
    *,
    runner: CommandRunner | None = None,
    primary_ip: str | None = None,
) -> list[str]:
    """Detect active LAN IPv4 addresses (filtering out loopback, link-local, and proxy fake-IP TUN)."""
    cmd_runner = runner or _default_launchd_runner
    eff_primary = primary_ip if primary_ip is not None else _probe_primary_lan_ip()
    if eff_primary and not is_usable_lan_ipv4(eff_primary):
        eff_primary = None

    iface_ips: list[str] = []
    if sys.platform.startswith("linux") and shutil.which("ip"):
        try:
            res = cmd_runner(["ip", "-4", "-o", "addr", "show", "up"], 2.0)
            if res.returncode == 0:
                iface_ips = _parse_ip_addr_lan_ips(res.stdout)
        except Exception:
            pass
    if not iface_ips and shutil.which("ifconfig"):
        try:
            res = cmd_runner(["ifconfig"], 2.0)
            if res.returncode == 0:
                iface_ips = _parse_ifconfig_lan_ips(res.stdout)
        except Exception:
            pass

    candidates: list[str] = []
    if eff_primary:
        candidates.append(eff_primary)
    for ip in iface_ips:
        if ip not in candidates:
            candidates.append(ip)

    if not candidates:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = str(info[4][0])
                if is_usable_lan_ipv4(ip) and ip not in candidates:
                    candidates.append(ip)
        except OSError:
            pass

    # Prefer primary route IP first, then RFC1918 private LAN IPs, then other usable IPs
    rfc1918 = [ip for ip in candidates if _is_rfc1918(ip)]
    other = [ip for ip in candidates if not _is_rfc1918(ip)]
    ordered = rfc1918 + other
    if eff_primary and eff_primary in ordered:
        ordered.remove(eff_primary)
        ordered.insert(0, eff_primary)
    return ordered


def format_web_url(host: str, port: int) -> str:
    display_host = "127.0.0.1" if is_wildcard_host(host) else host.strip()
    return f"http://{display_host}:{port}"


def format_lan_web_urls(
    host: str,
    port: int,
    *,
    lan_ips: list[str] | None = None,
) -> list[str]:
    """Return LAN-accessible URL(s) for `(host, port)`, or `[]` when bound to loopback only."""
    h = host.strip()
    if is_loopback_host(h):
        return []
    if is_wildcard_host(h):
        ips = lan_ips if lan_ips is not None else detect_lan_ips()
        return [f"http://{ip}:{port}" for ip in ips]
    return [f"http://{h}:{port}"]


def extract_web_bind_from_argv(argv: list[str]) -> tuple[str, int] | None:
    """Parse `(host, port)` from a `cairn ... web ...` argv list, if it runs the web server."""
    if "web" not in argv:
        return None
    host = DEFAULT_WEB_HOST
    port = DEFAULT_WEB_PORT
    for i, token in enumerate(argv):
        if token == "--host" and i + 1 < len(argv):
            host = argv[i + 1].strip() or DEFAULT_WEB_HOST
        elif token.startswith("--host="):
            host = token.split("=", 1)[1].strip() or DEFAULT_WEB_HOST
        elif token == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                pass
        elif token.startswith("--port="):
            try:
                port = int(token.split("=", 1)[1])
            except ValueError:
                pass
    return host, port


def is_port_in_use(host: str, port: int) -> bool:
    """Fast local TCP check to detect whether `(host, port)` is already bound."""
    probe_host = "127.0.0.1" if is_wildcard_host(host) else host.strip()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((probe_host, port)) == 0


def probe_local_cairn_web(host: str = "127.0.0.1", port: int = 8787) -> dict[str, Any] | None:
    """Probe `http://<host>:<port>/api/health` to detect an already-running Cairn Web instance."""
    url = format_web_url(host, port)
    try:
        req = urllib.request.Request(f"{url}/api/health", method="GET")
        with urllib.request.urlopen(req, timeout=0.35) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("service") == "cairn-web":
                return {
                    "pid": 0,
                    "host": host,
                    "port": port,
                    "url": url,
                    "api_docs_url": f"{url}/api/docs",
                    "detected_via": "health_probe",
                }
    except Exception:
        return None
    return None


def _is_posix_pid_alive(pid: int) -> bool:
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

    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode != 0:
            return False
        stat = res.stdout.strip()
        return bool(stat) and not stat.startswith("Z")
    except Exception:
        return True


def write_web_runtime(data_dir: Path, *, pid: int, host: str, port: int) -> Path:
    """Atomically record active local Cairn Web server endpoint in `<data_dir>/.web.json`."""
    web_file = data_dir.resolve() / ".web.json"
    web_file.parent.mkdir(parents=True, exist_ok=True)
    url = format_web_url(host, port)
    lan_urls = format_lan_web_urls(host, port)
    payload = {
        "pid": pid,
        "host": host,
        "port": port,
        "url": url,
        "lan_url": lan_urls[0] if lan_urls else "",
        "lan_urls": lan_urls,
        "api_docs_url": f"{url}/api/docs",
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    tmp = web_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, web_file)
    return web_file


def remove_web_runtime(data_dir: Path, *, pid: int | None = None) -> None:
    """Remove `<data_dir>/.web.json` (guarded by PID match when provided)."""
    web_file = data_dir.resolve() / ".web.json"
    if not web_file.exists():
        return
    try:
        if pid is not None:
            raw = json.loads(web_file.read_text(encoding="utf-8"))
            if int(raw.get("pid", 0)) != pid:
                return
        web_file.unlink(missing_ok=True)
    except Exception:
        pass


def read_web_runtime(
    data_dir: Path,
    *,
    clean_stale: bool = True,
    probe_default_port: bool = False,
) -> dict[str, Any] | None:
    """Return active local Cairn Web server metadata if its PID is still alive."""
    web_file = data_dir.resolve() / ".web.json"
    if web_file.exists():
        try:
            raw = json.loads(web_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and _is_posix_pid_alive(int(raw.get("pid", 0))):
                return raw
        except Exception:
            pass
        if clean_stale:
            web_file.unlink(missing_ok=True)

    if probe_default_port:
        return probe_local_cairn_web("127.0.0.1", 8787)
    return None


@dataclass(frozen=True)
class DaemonState:
    pid: int
    target: str
    mode: str
    argv: list[str]
    cwd: str
    log_file: str
    started_at: str
    web_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DaemonState:
        return cls(
            pid=int(data["pid"]),
            target=str(data.get("target", DaemonTarget.ALL.value)),
            mode=str(data.get("mode", "signal_only")),
            argv=[str(x) for x in data.get("argv", [])],
            cwd=str(data.get("cwd", "")),
            log_file=str(data.get("log_file", "")),
            started_at=str(data.get("started_at", "")),
            web_url=str(data.get("web_url", "")),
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
        host: str = DEFAULT_WEB_HOST,
        port: int = DEFAULT_WEB_PORT,
    ) -> list[str]:
        base = [sys.executable, "-m", "cairn.cli.main"]
        if target == DaemonTarget.BOT:
            return [*base, "bot"]
        if target == DaemonTarget.WEB:
            return [
                *base,
                "web",
                "--host",
                host,
                "--port",
                str(port),
                "--no-open",
                "--universe-file",
                str(universe_file),
                "--strategies-file",
                str(strategies_file),
            ]
        if target == DaemonTarget.ALL:
            return [
                *base,
                "web",
                "--host",
                host,
                "--port",
                str(port),
                "--no-open",
                "--auto-monitor",
                "--mode",
                mode,
                "--universe-file",
                str(universe_file),
                "--strategies-file",
                str(strategies_file),
            ]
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
        web_url: str = "",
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
            web_url=web_url,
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
        web_url: str | None = None,
        timeout: float = 10.0,
        force: bool = False,
        startup_wait: float = 1.0,
    ) -> tuple[DaemonState | None, DaemonState]:
        prev = self.read_state()
        stopped = self.stop(timeout=timeout, force=force)

        if argv is not None:
            next_argv = list(argv)
            next_target = target or (prev.target if prev else DaemonTarget.ALL.value)
            next_mode = mode or (prev.mode if prev else "signal_only")
            next_web_url = web_url if web_url is not None else (prev.web_url if prev else "")
        elif prev is not None and prev.argv:
            next_argv = list(prev.argv)
            next_target = target or prev.target
            next_mode = mode or prev.mode
            next_web_url = web_url if web_url is not None else prev.web_url
        else:
            eff_target = DaemonTarget(target) if target else DaemonTarget.ALL
            eff_mode = mode or "signal_only"
            next_argv = self.build_command(target=eff_target, mode=eff_mode)
            next_target = eff_target.value
            next_mode = eff_mode
            next_web_url = (
                web_url
                if web_url is not None
                else (format_web_url(DEFAULT_WEB_HOST, DEFAULT_WEB_PORT) if eff_target in (DaemonTarget.ALL, DaemonTarget.WEB) else "")
            )

        started = self.start(
            next_argv,
            target=next_target,
            mode=next_mode,
            web_url=next_web_url,
            startup_wait=startup_wait,
        )
        return stopped, started

    # --- macOS launchd KeepAlive Auto-Start Management (`com.cairn.daemon`) ---

    def build_launchd_plist(
        self,
        *,
        target: DaemonTarget = DaemonTarget.ALL,
        mode: str = "signal_only",
        universe_file: Path | None = None,
        strategies_file: Path | None = None,
        host: str = DEFAULT_WEB_HOST,
        port: int = DEFAULT_WEB_PORT,
        prevent_idle_sleep: bool = True,
        cairn_home: Path | None = None,
    ) -> dict[str, Any]:
        eff_home = (cairn_home or self.work_dir).expanduser().resolve()
        eff_uni = (universe_file or (eff_home / "config" / "universe.yaml")).expanduser().resolve()
        eff_strat = (strategies_file or (eff_home / "config" / "strategies.yaml")).expanduser().resolve()

        cli_base = _resolve_cairn_cli_bin()
        if target == DaemonTarget.BOT:
            sub_argv = [*cli_base, "bot"]
        elif target == DaemonTarget.WEB:
            sub_argv = [
                *cli_base,
                "web",
                "--host",
                host,
                "--port",
                str(port),
                "--no-open",
                "--universe-file",
                str(eff_uni),
                "--strategies-file",
                str(eff_strat),
            ]
        elif target == DaemonTarget.MONITOR:
            sub_argv = [
                *cli_base,
                "monitor",
                "--mode",
                mode,
                "--universe-file",
                str(eff_uni),
                "--strategies-file",
                str(eff_strat),
            ]
        else:
            sub_argv = [
                *cli_base,
                "web",
                "--host",
                host,
                "--port",
                str(port),
                "--no-open",
                "--auto-monitor",
                "--mode",
                mode,
                "--universe-file",
                str(eff_uni),
                "--strategies-file",
                str(eff_strat),
            ]

        prog_args = (
            ["/usr/bin/caffeinate", "-i", *sub_argv]
            if prevent_idle_sleep and Path("/usr/bin/caffeinate").is_file()
            else sub_argv
        )
        home_str = str(Path.home())
        return {
            "Label": DAEMON_LAUNCHD_LABEL,
            "ProgramArguments": prog_args,
            "WorkingDirectory": str(eff_home),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 15,
            "StandardOutPath": str(self.log_file),
            "StandardErrorPath": str(self.log_file),
            "EnvironmentVariables": {
                "CAIRN_HOME": str(eff_home),
                "HOME": home_str,
                "PATH": _DAEMON_LAUNCHD_PATH.format(home=home_str),
                "PYTHONUNBUFFERED": "1",
                "COLUMNS": "140",
            },
        }

    def get_launchd_status(
        self,
        *,
        launchagents_dir: Path | None = None,
        runner: CommandRunner | None = None,
        platform_name: str | None = None,
    ) -> dict[str, Any]:
        plat = platform_name or sys.platform
        supported = plat == "darwin"
        la_dir = launchagents_dir if launchagents_dir is not None else (Path.home() / "Library" / "LaunchAgents")
        plist_path = la_dir / f"{DAEMON_LAUNCHD_LABEL}.plist"
        installed = plist_path.is_file()
        loaded = False
        pid: int | None = None
        cmd_runner = runner or _default_launchd_runner

        if supported and installed:
            uid = os.getuid()
            res = cmd_runner(["launchctl", "print", f"gui/{uid}/{DAEMON_LAUNCHD_LABEL}"], 10.0)
            loaded = res.returncode == 0
            if loaded:
                for line in res.stdout.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("pid = "):
                        val = stripped.split("=", 1)[1].strip()
                        if val.isdigit():
                            pid = int(val)
                            break

        web_host: str | None = None
        web_port: int | None = None
        if installed:
            try:
                with open(plist_path, "rb") as fp:
                    pdata = plistlib.load(fp)
                prog_args = pdata.get("ProgramArguments")
                if isinstance(prog_args, list):
                    bind = extract_web_bind_from_argv([str(x) for x in prog_args])
                    if bind is not None:
                        web_host, web_port = bind
            except Exception:
                pass

        return {
            "supported": supported,
            "label": DAEMON_LAUNCHD_LABEL,
            "installed": installed,
            "loaded": loaded,
            "pid": pid,
            "plist_path": str(plist_path),
            "log_path": str(self.log_file),
            "web_host": web_host,
            "web_port": web_port,
        }

    def install_launchd_agent(
        self,
        *,
        target: DaemonTarget = DaemonTarget.ALL,
        mode: str = "signal_only",
        universe_file: Path | None = None,
        strategies_file: Path | None = None,
        host: str = DEFAULT_WEB_HOST,
        port: int = DEFAULT_WEB_PORT,
        prevent_idle_sleep: bool = True,
        cairn_home: Path | None = None,
        launchagents_dir: Path | None = None,
        runner: CommandRunner | None = None,
        platform_name: str | None = None,
    ) -> dict[str, Any]:
        plat = platform_name or sys.platform
        if plat != "darwin":
            raise DaemonError("`install-launchd` 仅支持 macOS；Linux 请使用 systemd。")

        cmd_runner = runner or _default_launchd_runner
        la_dir = launchagents_dir if launchagents_dir is not None else (Path.home() / "Library" / "LaunchAgents")
        la_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        plist_path = la_dir / f"{DAEMON_LAUNCHD_LABEL}.plist"

        # Gracefully stop any unmanaged Popen daemon first so ports / single WS don't collide
        st = self.status(clean_stale=True)
        if st.running and st.state is not None:
            self.stop(timeout=10.0, force=True)

        payload = self.build_launchd_plist(
            target=target,
            mode=mode,
            universe_file=universe_file,
            strategies_file=strategies_file,
            host=host,
            port=port,
            prevent_idle_sleep=prevent_idle_sleep,
            cairn_home=cairn_home,
        )
        tmp = plist_path.with_suffix(".plist.tmp")
        with open(tmp, "wb") as fp:
            plistlib.dump(payload, fp, fmt=plistlib.FMT_XML, sort_keys=True)
        os.replace(tmp, plist_path)

        uid = os.getuid()
        domain = f"gui/{uid}"
        service_target = f"{domain}/{DAEMON_LAUNCHD_LABEL}"
        bootout = cmd_runner(["launchctl", "bootout", service_target], 10.0)
        if runner is None and bootout.returncode == 0:
            # macOS `launchctl bootout` tears down services asynchronously; wait until unloaded before bootstrap
            unload_deadline = time.monotonic() + 5.0
            while time.monotonic() < unload_deadline:
                probe = cmd_runner(["launchctl", "print", service_target], 5.0)
                if probe.returncode != 0:
                    break
                time.sleep(0.2)
        boot = cmd_runner(["launchctl", "bootstrap", domain, str(plist_path)], 15.0)
        if boot.returncode != 0:
            legacy = cmd_runner(["launchctl", "load", "-w", str(plist_path)], 15.0)
            if legacy.returncode != 0:
                err = (boot.stderr or legacy.stderr or "launchctl bootstrap failed").strip()
                raise DaemonError(f"启用 {DAEMON_LAUNCHD_LABEL} 失败: {err}")

        return self.get_launchd_status(
            launchagents_dir=la_dir,
            runner=cmd_runner,
            platform_name=plat,
        )

    def uninstall_launchd_agent(
        self,
        *,
        launchagents_dir: Path | None = None,
        runner: CommandRunner | None = None,
        platform_name: str | None = None,
    ) -> dict[str, Any]:
        plat = platform_name or sys.platform
        la_dir = launchagents_dir if launchagents_dir is not None else (Path.home() / "Library" / "LaunchAgents")
        plist_path = la_dir / f"{DAEMON_LAUNCHD_LABEL}.plist"
        cmd_runner = runner or _default_launchd_runner
        if plat == "darwin":
            uid = os.getuid()
            cmd_runner(["launchctl", "bootout", f"gui/{uid}/{DAEMON_LAUNCHD_LABEL}"], 10.0)
        if plist_path.exists():
            try:
                plist_path.unlink()
            except OSError:
                pass
        return self.get_launchd_status(
            launchagents_dir=la_dir,
            runner=cmd_runner,
            platform_name=plat,
        )

    def restart_launchd_agent(
        self,
        *,
        launchagents_dir: Path | None = None,
        runner: CommandRunner | None = None,
        platform_name: str | None = None,
    ) -> dict[str, Any]:
        plat = platform_name or sys.platform
        if plat != "darwin":
            raise DaemonError("launchd 仅支持 macOS。")
        cmd_runner = runner or _default_launchd_runner
        uid = os.getuid()
        res = cmd_runner(["launchctl", "kickstart", "-k", f"gui/{uid}/{DAEMON_LAUNCHD_LABEL}"], 15.0)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "launchctl kickstart failed").strip()
            raise DaemonError(f"重启 launchd 守护进程失败: {err}")
        return self.get_launchd_status(
            launchagents_dir=launchagents_dir,
            runner=cmd_runner,
            platform_name=plat,
        )
