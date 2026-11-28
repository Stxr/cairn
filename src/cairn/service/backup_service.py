"""Unified Google Drive (rclone) incremental backup service & macOS launchd scheduler.

Design principles:
- 100% deterministic pure Python + rclone + macOS launchd (zero AI / zero token usage).
- Shared equally across CLI (`cairn backup`), Web UI (`/api/backup/*`), and Feishu bot (`/backup`).
- WAL-safe SQLite online backup (`sqlite3.Connection.backup` + `PRAGMA quick_check`) so live
  `cairn sync` / `cairn web` / `sync_tushare_archive.py` processes are never blocked or corrupted.
- Cross-process atomic lock (`data/.backup.lock`) prevents overlapping manual & scheduled runs.
- Strictly excludes `.env`, secrets, tokens, temp files, and runtime locks from cloud uploads.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cairn.core.config import CairnSettings

LAUNCHD_LABEL = "com.cairn.gdrive-backup"
VALID_INTERVAL_HOURS: tuple[int, ...] = (1, 2, 4, 6, 12, 24)
DEFAULT_LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

RCLONE_TRANSFER_FLAGS: tuple[str, ...] = (
    "--transfers",
    "4",
    "--checkers",
    "8",
    "--tpslimit",
    "8",
    "--tpslimit-burst",
    "8",
    "--fast-list",
    "--retries",
    "5",
    "--low-level-retries",
    "10",
    "--stats-one-line",
)

RCLONE_FILTER_FLAGS: tuple[str, ...] = (
    "--exclude",
    "*.tmp",
    "--exclude",
    "*.tmp.*",
    "--exclude",
    "*.lock",
    "--exclude",
    "*.part",
    "--exclude",
    "*.bak",
    "--exclude",
    ".DS_Store",
    "--exclude",
    ".env*",
    "--exclude",
    "*secret*",
    "--exclude",
    "*token*",
    "--exclude",
    "*.key",
)

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_command_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in cur_path.split(":"):
            cur_path = f"{extra}:{cur_path}" if cur_path else extra
    env["PATH"] = cur_path
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                total += fpath.stat().st_size
            except OSError:
                continue
    return total


def _extract_remote_name(remote_spec: str) -> str:
    spec = remote_spec.strip()
    if ":" not in spec:
        return spec
    return spec.split(":", 1)[0].strip()


def _resolve_rclone_bin(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("rclone")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/rclone", "/usr/local/bin/rclone"):
        if Path(candidate).is_file():
            return candidate
    return None


def _resolve_cairn_program_args() -> list[str]:
    """Return stable executable argv for launchd (works without shell PATH expansion)."""
    cairn_bin = shutil.which("cairn")
    if cairn_bin and Path(cairn_bin).is_file():
        return [str(Path(cairn_bin).resolve())]
    home_local = Path.home() / ".local" / "bin" / "cairn"
    if home_local.is_file():
        return [str(home_local.resolve())]
    return [sys.executable, "-m", "cairn.cli.main"]


class BackupService:
    """Unified cloud backup orchestrator & macOS launchd periodic scheduler."""

    def __init__(
        self,
        settings: CairnSettings,
        *,
        remote: str | None = None,
        rclone_bin: str | None = None,
        command_runner: CommandRunner | None = None,
        launchagents_dir: Path | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.settings = settings
        self.remote = (remote or settings.cairn_backup_remote or "gdrive:cairn-backup").strip()
        self._explicit_rclone_bin = rclone_bin
        self._runner: CommandRunner = command_runner or _default_command_runner
        self._launchagents_dir = (
            launchagents_dir
            if launchagents_dir is not None
            else (Path.home() / "Library" / "LaunchAgents")
        )
        self._platform = platform_name or sys.platform

        self.lock_path = self.settings.cairn_data_dir / ".backup.lock"
        self.state_path = self.settings.cairn_data_dir / "backup_state.json"
        self.log_path = self.settings.cairn_logs_dir / "gdrive-backup.log"
        self.launchd_log_path = self.settings.cairn_logs_dir / "gdrive-backup-launchd.log"

        self._thread_lock = threading.Lock()
        self._bg_thread: threading.Thread | None = None

    @property
    def plist_path(self) -> Path:
        return self._launchagents_dir / f"{LAUNCHD_LABEL}.plist"

    # --- Atomic State & Cross-Process Lock Helpers ---

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_state(self, payload: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _append_log(self, line: str) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] {line}\n")
        except OSError:
            pass

    def read_active_lock(self) -> dict[str, Any] | None:
        """Return active backup lock metadata if a backup process is running; clean stale locks."""
        if not self.lock_path.exists():
            return None
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            pid = int(data.get("pid", 0))
        except Exception:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            return None

        if not _is_pid_alive(pid):
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            return None
        return data

    def _acquire_lock(self, *, source: str, remote: str) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "source": source,
                "remote": remote,
                "started_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        )
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                return
            except FileExistsError:
                active = self.read_active_lock()
                if active is not None:
                    raise RuntimeError(
                        f"已有备份任务正在运行（来源={active.get('source', 'unknown')} · PID={active.get('pid')}）。"
                    )
        raise RuntimeError("无法获取备份执行锁，请稍后重试。")

    def _release_lock(self) -> None:
        if not self.lock_path.exists():
            return
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if int(data.get("pid", 0)) == os.getpid():
                self.lock_path.unlink()
        except Exception:
            pass

    # --- Rclone Inspection ---

    def _check_rclone_remote(self, rclone_bin: str, remote_spec: str) -> bool:
        target_name = _extract_remote_name(remote_spec)
        if not target_name:
            return False
        res = self._runner([rclone_bin, "listremotes"], 15.0)
        if res.returncode != 0:
            return False
        remotes = {line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()}
        return target_name in remotes

    def _fetch_remote_info(self, rclone_bin: str, remote_spec: str) -> dict[str, Any]:
        root_name = f"{_extract_remote_name(remote_spec)}:"
        info: dict[str, Any] = {
            "quota_total_bytes": None,
            "quota_used_bytes": None,
            "quota_free_bytes": None,
            "backup_bytes": None,
            "backup_file_count": None,
            "remote_error": None,
        }
        try:
            about_res = self._runner([rclone_bin, "about", root_name, "--json"], 20.0)
            if about_res.returncode == 0 and about_res.stdout.strip():
                about = json.loads(about_res.stdout)
                info["quota_total_bytes"] = about.get("total")
                info["quota_used_bytes"] = about.get("used")
                info["quota_free_bytes"] = about.get("free")
            elif about_res.stderr.strip():
                info["remote_error"] = about_res.stderr.strip().splitlines()[-1]
        except Exception as exc:
            info["remote_error"] = str(exc)

        try:
            size_res = self._runner([rclone_bin, "size", remote_spec, "--json"], 25.0)
            if size_res.returncode == 0 and size_res.stdout.strip():
                sz = json.loads(size_res.stdout)
                info["backup_bytes"] = sz.get("bytes")
                info["backup_file_count"] = sz.get("count")
        except Exception:
            pass
        return info

    # --- SQLite WAL-Safe Hot Snapshot ---

    @staticmethod
    def create_sqlite_snapshot(src_path: Path, dst_path: Path, *, timeout: float = 15.0) -> int:
        """Create a WAL-consistent SQLite snapshot via stdlib `.backup()` and verify `PRAGMA quick_check`."""
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        src_conn = sqlite3.connect(str(src_path), timeout=timeout)
        dst_conn = sqlite3.connect(str(dst_path))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            row = dst_conn.execute("PRAGMA quick_check;").fetchone()
            check_val = str(row[0]) if row else "unknown"
            if check_val.lower() != "ok":
                raise RuntimeError(f"SQLite 快照完整性校验失败: {check_val}")
        finally:
            dst_conn.close()
            src_conn.close()
        return dst_path.stat().st_size

    # --- Backup Execution ---

    def run_backup(
        self,
        *,
        source: str = "cli",
        remote: str | None = None,
        data_only: bool = False,
        mirror: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run a full/incremental Cairn backup to Google Drive via rclone."""
        target_remote = (remote or self.remote).strip()
        rclone_bin = _resolve_rclone_bin(self._explicit_rclone_bin)
        if not rclone_bin:
            raise RuntimeError("未找到 `rclone` 命令，请先执行 `brew install rclone`。")
        if not self._check_rclone_remote(rclone_bin, target_remote):
            rname = _extract_remote_name(target_remote)
            raise RuntimeError(f"rclone 未配置名为 `{rname}` 的远程存储，请先运行 `rclone config`。")

        self._acquire_lock(source=source, remote=target_remote)
        started_at = datetime.now(timezone.utc)
        t0 = time.monotonic()
        action = "sync" if mirror else "copy"
        prev_state = self._read_state()

        if not dry_run:
            self._write_state(
                {
                    **prev_state,
                    "remote": target_remote,
                    "last_run_at": started_at.isoformat(),
                    "last_source": source,
                    "last_status": "running",
                    "last_error": None,
                }
            )
        self._append_log(
            f"START backup source={source} remote={target_remote} mode={action} data_only={data_only} dry_run={dry_run}"
        )

        base_flags = list(RCLONE_TRANSFER_FLAGS)
        if dry_run:
            base_flags.append("--dry-run")

        stages: list[dict[str, Any]] = []
        sqlite_snapshot_bytes = 0
        tmp_dir: Path | None = None

        try:
            # 1. SQLite WAL-safe hot snapshot
            sqlite_src = self.settings.cairn_data_dir / "cairn_state.sqlite"
            if sqlite_src.is_file():
                tmp_dir = Path(tempfile.mkdtemp(prefix="cairn-backup-snap-"))
                snap_file = tmp_dir / "cairn_state.sqlite"
                sqlite_snapshot_bytes = self.create_sqlite_snapshot(sqlite_src, snap_file)
                cmd = [
                    rclone_bin,
                    "copyto",
                    str(snap_file),
                    f"{target_remote}/data/cairn_state.sqlite",
                    *base_flags,
                ]
                res = self._runner(cmd, 600.0)
                if res.returncode != 0:
                    err = (res.stderr or res.stdout or "").strip()
                    raise RuntimeError(f"上传 SQLite 快照失败: {err[:400]}")
                stages.append(
                    {
                        "name": "sqlite_snapshot",
                        "ok": True,
                        "bytes": sqlite_snapshot_bytes,
                    }
                )
                self._append_log(f"OK sqlite_snapshot ({sqlite_snapshot_bytes} bytes)")

            # 2-5. Directory incremental syncs (strictly excludes .env / secrets / locks)
            dir_targets: list[tuple[str, Path, str]] = [
                ("market_cache", self.settings.cairn_data_dir / "cache", f"{target_remote}/data/cache"),
                ("macro_archive", self.settings.cairn_data_dir / "macro", f"{target_remote}/data/macro"),
            ]
            if not data_only:
                dir_targets.extend(
                    [
                        ("config", self.settings.config_dir, f"{target_remote}/config"),
                        ("reports", self.settings.cairn_reports_dir, f"{target_remote}/reports"),
                    ]
                )

            for stage_name, local_dir, remote_dir in dir_targets:
                if not local_dir.is_dir():
                    continue
                cmd = [
                    rclone_bin,
                    action,
                    str(local_dir),
                    remote_dir,
                    *base_flags,
                    *RCLONE_FILTER_FLAGS,
                ]
                res = self._runner(cmd, 3600.0)
                if res.returncode != 0:
                    err = (res.stderr or res.stdout or "").strip()
                    raise RuntimeError(f"同步 {stage_name} 失败: {err[:400]}")
                stages.append({"name": stage_name, "ok": True})
                self._append_log(f"OK {stage_name} -> {remote_dir}")

            finished_at = datetime.now(timezone.utc)
            duration_sec = round(time.monotonic() - t0, 2)
            local_bytes = _dir_size_bytes(self.settings.cairn_data_dir)
            result: dict[str, Any] = {
                "ok": True,
                "dry_run": dry_run,
                "remote": target_remote,
                "source": source,
                "mode": action,
                "data_only": data_only,
                "started_at": started_at.isoformat(),
                "finished_at": finished_at.isoformat(),
                "duration_seconds": duration_sec,
                "sqlite_snapshot_bytes": sqlite_snapshot_bytes,
                "local_data_bytes": local_bytes,
                "local_data_mb": round(local_bytes / (1024 * 1024), 2),
                "stages": stages,
                "error": None,
            }
            if not dry_run:
                self._write_state(
                    {
                        "remote": target_remote,
                        "last_run_at": started_at.isoformat(),
                        "last_finished_at": finished_at.isoformat(),
                        "last_duration_seconds": duration_sec,
                        "last_source": source,
                        "last_status": "ok",
                        "last_error": None,
                        "sqlite_snapshot_bytes": sqlite_snapshot_bytes,
                        "stages": stages,
                        "log_file": str(self.log_path),
                    }
                )
            self._append_log(f"DONE backup ok duration={duration_sec}s stages={len(stages)}")
            return result
        except Exception as exc:
            finished_at = datetime.now(timezone.utc)
            duration_sec = round(time.monotonic() - t0, 2)
            err_msg = str(exc)
            if not dry_run:
                self._write_state(
                    {
                        **prev_state,
                        "remote": target_remote,
                        "last_run_at": started_at.isoformat(),
                        "last_finished_at": finished_at.isoformat(),
                        "last_duration_seconds": duration_sec,
                        "last_source": source,
                        "last_status": "error",
                        "last_error": err_msg,
                        "stages": stages,
                        "log_file": str(self.log_path),
                    }
                )
            self._append_log(f"ERROR backup failed duration={duration_sec}s err={err_msg}")
            raise
        finally:
            if tmp_dir is not None and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            self._release_lock()

    def start_backup_background(
        self,
        *,
        source: str = "web",
        remote: str | None = None,
        data_only: bool = False,
        mirror: bool = False,
        dry_run: bool = False,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Trigger an asynchronous background backup thread (non-blocking for Web/Feishu)."""
        target_remote = (remote or self.remote).strip()
        rclone_bin = _resolve_rclone_bin(self._explicit_rclone_bin)
        if not rclone_bin:
            raise RuntimeError("未找到 `rclone` 命令，请先执行 `brew install rclone`。")
        if not self._check_rclone_remote(rclone_bin, target_remote):
            rname = _extract_remote_name(target_remote)
            raise RuntimeError(f"rclone 未配置名为 `{rname}` 的远程存储，请先运行 `rclone config`。")

        with self._thread_lock:
            active_lock = self.read_active_lock()
            if active_lock is not None or (self._bg_thread is not None and self._bg_thread.is_alive()):
                return {
                    "started": False,
                    "already_running": True,
                    "message": "已有备份任务正在后台执行中，无需重复触发。",
                    "status": self.get_status(include_remote=False),
                }

            def _worker() -> None:
                try:
                    res = self.run_backup(
                        source=source,
                        remote=target_remote,
                        data_only=data_only,
                        mirror=mirror,
                        dry_run=dry_run,
                    )
                    if on_complete is not None:
                        on_complete(res)
                except Exception as exc:
                    if on_complete is not None:
                        on_complete(
                            {
                                "ok": False,
                                "remote": target_remote,
                                "source": source,
                                "error": str(exc),
                            }
                        )

            t = threading.Thread(target=_worker, name="cairn-gdrive-backup", daemon=True)
            self._bg_thread = t
            t.start()

        # Give worker a brief beat to acquire lock & write running state
        time.sleep(0.05)
        return {
            "started": True,
            "already_running": False,
            "message": f"已启动后台增量同步至 {target_remote}（WAL 热快照 + Parquet 增量）",
            "status": self.get_status(include_remote=False),
        }

    # --- macOS launchd Periodic Pure-Script Scheduler (0 AI) ---

    def build_launchd_plist(
        self,
        *,
        interval_hours: int = 6,
        remote: str | None = None,
        data_only: bool = False,
    ) -> dict[str, Any]:
        if interval_hours not in VALID_INTERVAL_HOURS:
            raise ValueError(f"定时同步间隔仅支持 {VALID_INTERVAL_HOURS} 小时，收到 {interval_hours}。")
        target_remote = (remote or self.remote).strip()
        argv = [*_resolve_cairn_program_args(), "backup", "run", "--source", "launchd", "--remote", target_remote]
        if data_only:
            argv.append("--data-only")

        return {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": argv,
            "StartInterval": int(interval_hours * 3600),
            "RunAtLoad": False,
            "WorkingDirectory": str(self.settings.cairn_home),
            "EnvironmentVariables": {
                "PATH": DEFAULT_LAUNCHD_PATH,
                "CAIRN_HOME": str(self.settings.cairn_home),
            },
            "StandardOutPath": str(self.launchd_log_path),
            "StandardErrorPath": str(self.launchd_log_path),
            "Nice": 10,
            "ProcessType": "Background",
        }

    def get_schedule_status(self) -> dict[str, Any]:
        supported = self._platform == "darwin"
        plist_exists = self.plist_path.is_file()
        interval_hours = self.settings.cairn_backup_interval_hours
        remote_spec = self.remote
        data_only = False
        loaded = False

        if plist_exists:
            try:
                with open(self.plist_path, "rb") as f:
                    plist_data = plistlib.load(f)
                start_interval = int(plist_data.get("StartInterval", interval_hours * 3600))
                interval_hours = max(1, round(start_interval / 3600))
                argv = [str(x) for x in (plist_data.get("ProgramArguments") or [])]
                if "--remote" in argv:
                    idx = argv.index("--remote")
                    if idx + 1 < len(argv):
                        remote_spec = argv[idx + 1]
                data_only = "--data-only" in argv
            except Exception:
                pass

        if supported and plist_exists:
            uid = os.getuid()
            chk = self._runner(["launchctl", "print", f"gui/{uid}/{LAUNCHD_LABEL}"], 10.0)
            loaded = chk.returncode == 0

        return {
            "supported": supported,
            "engine": "macos_launchd" if supported else "unsupported",
            "label": LAUNCHD_LABEL,
            "enabled": bool(plist_exists and loaded) if supported else False,
            "plist_exists": plist_exists,
            "loaded": loaded,
            "interval_hours": interval_hours,
            "remote": remote_spec,
            "data_only": data_only,
            "plist_path": str(self.plist_path),
            "log_path": str(self.launchd_log_path),
            "valid_intervals": list(VALID_INTERVAL_HOURS),
        }

    def configure_schedule(
        self,
        *,
        enabled: bool,
        interval_hours: int = 6,
        remote: str | None = None,
        data_only: bool = False,
    ) -> dict[str, Any]:
        """Install/update or disable the macOS launchd periodic backup job (pure local script, 0 AI)."""
        if self._platform != "darwin":
            raise RuntimeError("自动定时守护仅支持 macOS launchd；Linux 请使用 cron/systemd timer。")

        uid = os.getuid()
        domain = f"gui/{uid}"
        service_target = f"{domain}/{LAUNCHD_LABEL}"

        # Always bootout existing instance first (ignore not-loaded errors)
        if self.plist_path.exists():
            self._runner(["launchctl", "bootout", service_target], 10.0)

        if not enabled:
            if self.plist_path.exists():
                try:
                    self.plist_path.unlink()
                except OSError:
                    pass
            return self.get_schedule_status()

        plist_data = self.build_launchd_plist(
            interval_hours=interval_hours,
            remote=remote,
            data_only=data_only,
        )
        self.plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.launchd_log_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.plist_path.with_suffix(".plist.tmp")
        with open(tmp, "wb") as f:
            plistlib.dump(plist_data, f)
        os.replace(tmp, self.plist_path)

        boot = self._runner(["launchctl", "bootstrap", domain, str(self.plist_path)], 15.0)
        if boot.returncode != 0:
            # Fallback for older launchctl behavior or transient domain state
            legacy = self._runner(["launchctl", "load", "-w", str(self.plist_path)], 15.0)
            if legacy.returncode != 0:
                err = (boot.stderr or legacy.stderr or "launchctl bootstrap failed").strip()
                raise RuntimeError(f"启用 macOS launchd 定时同步失败: {err}")

        return self.get_schedule_status()

    # --- Unified Status Snapshot ---

    def get_status(self, *, include_remote: bool = False) -> dict[str, Any]:
        rclone_bin = _resolve_rclone_bin(self._explicit_rclone_bin)
        remote_configured = bool(rclone_bin and self._check_rclone_remote(rclone_bin, self.remote))
        active_lock = self.read_active_lock()
        bg_alive = self._bg_thread is not None and self._bg_thread.is_alive()
        running = active_lock is not None or bg_alive
        state = self._read_state()
        local_bytes = _dir_size_bytes(self.settings.cairn_data_dir)
        schedule = self.get_schedule_status()

        remote_info: dict[str, Any] = {
            "quota_total_bytes": None,
            "quota_used_bytes": None,
            "quota_free_bytes": None,
            "backup_bytes": None,
            "backup_file_count": None,
            "remote_error": None,
        }
        if include_remote and rclone_bin and remote_configured:
            remote_info = self._fetch_remote_info(rclone_bin, self.remote)

        return {
            "rclone_installed": rclone_bin is not None,
            "rclone_bin": rclone_bin,
            "remote": self.remote,
            "remote_configured": remote_configured,
            "running": running,
            "active_lock": active_lock,
            "local_data_bytes": local_bytes,
            "local_data_mb": round(local_bytes / (1024 * 1024), 2),
            "last_run_at": state.get("last_run_at"),
            "last_finished_at": state.get("last_finished_at"),
            "last_duration_seconds": state.get("last_duration_seconds"),
            "last_source": state.get("last_source"),
            "last_status": "running" if running else state.get("last_status", "never"),
            "last_error": state.get("last_error"),
            "sqlite_snapshot_bytes": state.get("sqlite_snapshot_bytes"),
            "log_file": str(self.log_path),
            "schedule": schedule,
            **remote_info,
        }
