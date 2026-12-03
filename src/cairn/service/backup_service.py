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

import fnmatch
import json
import os
import plistlib
import re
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

STAGE_TIMEOUT_SECONDS: dict[str, float] = {
    "sqlite_snapshot": 600.0,
    "config": 600.0,
    "reports": 1800.0,
    "macro_archive": 3600.0,
    "market_cache": 14400.0,
}

STAGE_LABELS: dict[str, str] = {
    "sqlite_snapshot": "SQLite 状态快照",
    "config": "观察池与策略配置",
    "reports": "回测报告归档",
    "macro_archive": "Tushare 宏观归档",
    "market_cache": "K 线 Parquet 缓存",
}

EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    "*.tmp",
    "*.tmp.*",
    "*.lock",
    "*.part",
    "*.bak",
    ".DS_Store",
    ".env*",
    "*secret*",
    "*token*",
    "*.key",
)

_RCLONE_PCT_RE = re.compile(r"(\d{1,3})%")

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


def _build_env_with_homebrew_path() -> dict[str, str]:
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in cur_path.split(":"):
            cur_path = f"{extra}:{cur_path}" if cur_path else extra
    env["PATH"] = cur_path
    return env


def _default_command_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=_build_env_with_homebrew_path(),
    )


def _is_excluded_filename(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, pat.lower()) for pat in EXCLUDED_FILE_PATTERNS)


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _run_rclone_streaming(
    cmd: list[str],
    timeout: float,
    on_stats: Callable[[str, int | None], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run rclone with live stderr stats streaming (e.g. `--stats=2s --stats-one-line`)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=_build_env_with_homebrew_path(),
    )
    stderr_lines: list[str] = []
    stdout_chunks: list[str] = []

    def _drain_stdout() -> None:
        if proc.stdout is None:
            return
        try:
            stdout_chunks.append(proc.stdout.read())
        except Exception:
            pass

    out_thread = threading.Thread(target=_drain_stdout, daemon=True)
    out_thread.start()

    deadline = time.monotonic() + timeout
    last_emit = 0.0
    try:
        if proc.stderr is not None:
            for raw_line in proc.stderr:
                line = raw_line.strip()
                if line:
                    stderr_lines.append(line)
                    if len(stderr_lines) > 200:
                        stderr_lines = stderr_lines[-100:]
                    now_m = time.monotonic()
                    if on_stats is not None and (now_m - last_emit >= 0.8):
                        # Extract concise rclone one-line stats snippet
                        if "Transferred:" in line or "Checks:" in line or "ETA" in line or "%" in line:
                            clean_line = re.sub(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+INFO\s*:\s*", "", line)
                            pct_m = _RCLONE_PCT_RE.search(clean_line)
                            pct = min(99, max(0, int(pct_m.group(1)))) if pct_m else None
                            on_stats(clean_line[:140], pct)
                            last_emit = now_m
                if time.monotonic() > deadline:
                    proc.kill()
                    raise subprocess.TimeoutExpired(cmd, timeout)
        remaining = max(1.0, deadline - time.monotonic())
        returncode = proc.wait(timeout=remaining)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    finally:
        out_thread.join(timeout=2.0)

    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout="".join(stdout_chunks),
        stderr="\n".join(stderr_lines),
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
        self._custom_runner_injected = command_runner is not None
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
        if not self._custom_runner_injected:
            base_flags.extend(["--stats", "2s", "-v"])
        if dry_run:
            base_flags.append("--dry-run")

        # Build the exact planned stage sequence upfront so UI can show 1/N .. N/N live progress.
        # Lightweight critical stages (config/reports/macro) run BEFORE the large market_cache
        # stage so a heavy Parquet catchup never starves config or macro backups.
        sqlite_src = self.settings.cairn_data_dir / "cairn_state.sqlite"
        planned_dirs: list[tuple[str, Path, str]] = []
        if not data_only:
            planned_dirs.extend(
                [
                    ("config", self.settings.config_dir, f"{target_remote}/config"),
                    ("reports", self.settings.cairn_reports_dir, f"{target_remote}/reports"),
                ]
            )
        planned_dirs.extend(
            [
                ("macro_archive", self.settings.cairn_data_dir / "macro", f"{target_remote}/data/macro"),
                ("market_cache", self.settings.cairn_data_dir / "cache", f"{target_remote}/data/cache"),
            ]
        )

        stages: list[dict[str, Any]] = []
        if sqlite_src.is_file():
            stages.append(
                {
                    "name": "sqlite_snapshot",
                    "label": STAGE_LABELS["sqlite_snapshot"],
                    "status": "pending",
                    "ok": False,
                    "duration_seconds": None,
                    "detail": "",
                }
            )
        for stage_name, local_dir, _ in planned_dirs:
            if local_dir.is_dir():
                stages.append(
                    {
                        "name": stage_name,
                        "label": STAGE_LABELS.get(stage_name, stage_name),
                        "status": "pending",
                        "ok": False,
                        "duration_seconds": None,
                        "detail": "",
                    }
                )

        stage_map: dict[str, dict[str, Any]] = {s["name"]: s for s in stages}
        stage_synced_at: dict[str, str] = dict(prev_state.get("stage_synced_at") or {})
        total_stages = max(1, len(stages))

        def _persist_progress(
            *,
            current_stage: str | None,
            current_detail: str = "",
            stage_pct: int | None = None,
        ) -> None:
            if dry_run:
                return
            completed = sum(1 for s in stages if s["status"] == "ok")
            if current_stage is None and completed == len(stages):
                overall_pct = 100
            else:
                frac = (stage_pct / 100.0) if stage_pct is not None else 0.0
                overall_pct = min(99, int(((completed + frac) / total_stages) * 100))
            progress_obj = {
                "completed_stages": completed,
                "total_stages": len(stages),
                "percent": overall_pct,
                "current_stage": current_stage,
                "current_label": STAGE_LABELS.get(current_stage, current_stage) if current_stage else None,
                "current_detail": current_detail,
                "elapsed_seconds": round(time.monotonic() - t0, 1),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self._write_state(
                {
                    **prev_state,
                    "remote": target_remote,
                    "last_run_at": started_at.isoformat(),
                    "last_source": source,
                    "last_status": "running",
                    "last_error": None,
                    "stages": stages,
                    "stage_synced_at": stage_synced_at,
                    "progress": progress_obj,
                    "log_file": str(self.log_path),
                }
            )

        def _exec_rclone(cmd: list[str], timeout: float, stage_name: str) -> subprocess.CompletedProcess[str]:
            if self._custom_runner_injected:
                return self._runner(cmd, timeout)

            def _on_stats(detail: str, pct: int | None) -> None:
                stage_map[stage_name]["detail"] = detail
                _persist_progress(
                    current_stage=stage_name,
                    current_detail=detail,
                    stage_pct=pct,
                )

            return _run_rclone_streaming(cmd, timeout, on_stats=_on_stats)

        sqlite_snapshot_bytes = 0
        tmp_dir: Path | None = None

        try:
            # 1. SQLite WAL-safe hot snapshot
            if sqlite_src.is_file():
                st_t0 = time.monotonic()
                stage_cutoff = datetime.now(timezone.utc).isoformat()
                stage_map["sqlite_snapshot"]["status"] = "running"
                stage_map["sqlite_snapshot"]["detail"] = "正在生成 WAL 一致性快照..."
                _persist_progress(
                    current_stage="sqlite_snapshot",
                    current_detail="正在生成 WAL 一致性快照并校验完整性...",
                    stage_pct=15,
                )
                tmp_dir = Path(tempfile.mkdtemp(prefix="cairn-backup-snap-"))
                snap_file = tmp_dir / "cairn_state.sqlite"
                sqlite_snapshot_bytes = self.create_sqlite_snapshot(sqlite_src, snap_file)
                stage_map["sqlite_snapshot"]["bytes"] = sqlite_snapshot_bytes
                stage_map["sqlite_snapshot"]["detail"] = f"正在上传快照 ({sqlite_snapshot_bytes / (1024 * 1024):.2f} MB)..."
                _persist_progress(
                    current_stage="sqlite_snapshot",
                    current_detail=stage_map["sqlite_snapshot"]["detail"],
                    stage_pct=45,
                )
                cmd = [
                    rclone_bin,
                    "copyto",
                    str(snap_file),
                    f"{target_remote}/data/cairn_state.sqlite",
                    *base_flags,
                ]
                snap_timeout = STAGE_TIMEOUT_SECONDS.get("sqlite_snapshot", 600.0)
                try:
                    res = _exec_rclone(cmd, snap_timeout, "sqlite_snapshot")
                except subprocess.TimeoutExpired as exc:
                    stage_map["sqlite_snapshot"]["status"] = "error"
                    stage_map["sqlite_snapshot"]["detail"] = f"上传超时（>{int(snap_timeout)}s）"
                    raise RuntimeError(
                        f"上传 SQLite 快照超时（>{int(snap_timeout)}s）"
                    ) from exc
                if res.returncode != 0:
                    stage_map["sqlite_snapshot"]["status"] = "error"
                    err = (res.stderr or res.stdout or "").strip()
                    raise RuntimeError(f"上传 SQLite 快照失败: {err[:400]}")
                stage_map["sqlite_snapshot"]["status"] = "ok"
                stage_map["sqlite_snapshot"]["ok"] = True
                stage_map["sqlite_snapshot"]["duration_seconds"] = round(time.monotonic() - st_t0, 2)
                stage_map["sqlite_snapshot"]["detail"] = f"{sqlite_snapshot_bytes / (1024 * 1024):.2f} MB"
                stage_synced_at["sqlite_snapshot"] = stage_cutoff
                _persist_progress(current_stage="sqlite_snapshot", current_detail="SQLite 快照上传完成", stage_pct=100)
                self._append_log(f"OK sqlite_snapshot ({sqlite_snapshot_bytes} bytes)")

            # 2-5. Directory incremental syncs (strictly excludes .env / secrets / locks)
            for stage_name, local_dir, remote_dir in planned_dirs:
                if not local_dir.is_dir():
                    continue
                st_t0 = time.monotonic()
                stage_cutoff = datetime.now(timezone.utc).isoformat()
                stage_map[stage_name]["status"] = "running"
                stage_map[stage_name]["detail"] = "正在比对并增量上传..."
                _persist_progress(
                    current_stage=stage_name,
                    current_detail=f"正在增量同步 {STAGE_LABELS.get(stage_name, stage_name)}...",
                    stage_pct=5,
                )
                cmd = [
                    rclone_bin,
                    action,
                    str(local_dir),
                    remote_dir,
                    *base_flags,
                    *RCLONE_FILTER_FLAGS,
                ]
                stage_timeout = STAGE_TIMEOUT_SECONDS.get(stage_name, 3600.0)
                try:
                    res = _exec_rclone(cmd, stage_timeout, stage_name)
                except subprocess.TimeoutExpired as exc:
                    stage_map[stage_name]["status"] = "error"
                    stage_map[stage_name]["duration_seconds"] = round(time.monotonic() - st_t0, 2)
                    stage_map[stage_name]["detail"] = (
                        f"同步超时（>{int(stage_timeout)}s，已上传部分文件，下次自动续传）"
                    )
                    raise RuntimeError(
                        f"同步 {stage_name} 超时（>{int(stage_timeout)}s），已完成部分增量上传，下次运行将自动断点续传"
                    ) from exc
                if res.returncode != 0:
                    stage_map[stage_name]["status"] = "error"
                    err = (res.stderr or res.stdout or "").strip()
                    raise RuntimeError(f"同步 {stage_name} 失败: {err[:400]}")
                stage_map[stage_name]["status"] = "ok"
                stage_map[stage_name]["ok"] = True
                stage_map[stage_name]["duration_seconds"] = round(time.monotonic() - st_t0, 2)
                if not stage_map[stage_name]["detail"] or "正在" in stage_map[stage_name]["detail"]:
                    stage_map[stage_name]["detail"] = "已完成增量校验"
                stage_synced_at[stage_name] = stage_cutoff
                _persist_progress(
                    current_stage=stage_name,
                    current_detail=f"{STAGE_LABELS.get(stage_name, stage_name)} 同步完成",
                    stage_pct=100,
                )
                self._append_log(f"OK {stage_name} -> {remote_dir}")

            finished_at = datetime.now(timezone.utc)
            duration_sec = round(time.monotonic() - t0, 2)
            local_bytes = _dir_size_bytes(self.settings.cairn_data_dir)
            done_progress = {
                "completed_stages": len(stages),
                "total_stages": len(stages),
                "percent": 100,
                "current_stage": None,
                "current_label": None,
                "current_detail": f"全部 {len(stages)} 个阶段备份完成（耗时 {duration_sec}s）",
                "elapsed_seconds": duration_sec,
                "updated_at": finished_at.isoformat(),
            }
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
                "progress": done_progress,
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
                        "stage_synced_at": stage_synced_at,
                        "progress": done_progress,
                        "log_file": str(self.log_path),
                    }
                )
            self._append_log(f"DONE backup ok duration={duration_sec}s stages={len(stages)}")
            return result
        except Exception as exc:
            finished_at = datetime.now(timezone.utc)
            duration_sec = round(time.monotonic() - t0, 2)
            err_msg = str(exc)
            for s in stages:
                if s.get("status") == "running":
                    s["status"] = "error"
            completed = sum(1 for s in stages if s["status"] == "ok")
            err_progress = {
                "completed_stages": completed,
                "total_stages": len(stages),
                "percent": int((completed / total_stages) * 100),
                "current_stage": None,
                "current_label": None,
                "current_detail": f"备份中断：{err_msg[:120]}",
                "elapsed_seconds": duration_sec,
                "updated_at": finished_at.isoformat(),
            }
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
                        "stage_synced_at": stage_synced_at,
                        "progress": err_progress,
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

    # --- Local vs Last-Backup Diff Inspection (0 Network Calls) ---

    def compute_stage_diffs(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Inspect each backup scope locally to tell which scopes are backed up vs have pending changes."""
        last_ok = state.get("last_status") == "ok"
        fallback_synced_iso: str | None = state.get("last_finished_at") if last_ok else None
        per_stage_iso: dict[str, str] = dict(state.get("stage_synced_at") or {})
        completed_names = {
            str(s.get("name"))
            for s in (state.get("stages") or [])
            if isinstance(s, dict) and (s.get("ok") or s.get("status") == "ok")
        }

        def _stage_cutoff(name: str) -> tuple[str | None, float | None]:
            iso = per_stage_iso.get(name)
            if iso:
                return iso, _parse_iso_ts(iso)
            if fallback_synced_iso and (not completed_names or name in completed_names):
                return fallback_synced_iso, _parse_iso_ts(fallback_synced_iso)
            return None, None

        diffs: list[dict[str, Any]] = []

        # 1. SQLite state database (account for WAL file mtime when non-empty)
        sqlite_src = self.settings.cairn_data_dir / "cairn_state.sqlite"
        if sqlite_src.is_file():
            synced_iso, cutoff_ts = _stage_cutoff("sqlite_snapshot")
            try:
                st = sqlite_src.stat()
                latest_mtime = st.st_mtime
                total_sz = st.st_size
                wal_path = self.settings.cairn_data_dir / "cairn_state.sqlite-wal"
                if wal_path.is_file():
                    wst = wal_path.stat()
                    if wst.st_size > 0:
                        latest_mtime = max(latest_mtime, wst.st_mtime)
                        total_sz += wst.st_size
            except OSError:
                latest_mtime = 0.0
                total_sz = 0
            # Allow 2s filesystem mtime tolerance
            is_pending = cutoff_ts is None or (latest_mtime > cutoff_ts + 2.0)
            diffs.append(
                {
                    "name": "sqlite_snapshot",
                    "label": STAGE_LABELS["sqlite_snapshot"],
                    "total_files": 1,
                    "backed_up_files": 0 if is_pending else 1,
                    "pending_files": 1 if is_pending else 0,
                    "total_bytes": total_sz,
                    "pending_bytes": total_sz if is_pending else 0,
                    "synced": not is_pending,
                    "last_synced_at": synced_iso,
                    "latest_mtime": datetime.fromtimestamp(latest_mtime, timezone.utc).isoformat()
                    if latest_mtime > 0
                    else None,
                }
            )

        # 2-5. Directory scopes (lightweight critical stages first, matching run_backup order)
        dir_scopes: list[tuple[str, Path]] = [
            ("config", self.settings.config_dir),
            ("reports", self.settings.cairn_reports_dir),
            ("macro_archive", self.settings.cairn_data_dir / "macro"),
            ("market_cache", self.settings.cairn_data_dir / "cache"),
        ]
        for name, folder in dir_scopes:
            if not folder.is_dir():
                continue
            synced_iso, cutoff_ts = _stage_cutoff(name)
            total_files = 0
            pending_files = 0
            total_bytes = 0
            pending_bytes = 0
            latest_mtime = 0.0
            for root, _, files in os.walk(folder):
                for fname in files:
                    if _is_excluded_filename(fname):
                        continue
                    fpath = Path(root) / fname
                    try:
                        fst = fpath.stat()
                    except OSError:
                        continue
                    total_files += 1
                    total_bytes += fst.st_size
                    if fst.st_mtime > latest_mtime:
                        latest_mtime = fst.st_mtime
                    if cutoff_ts is None or fst.st_mtime > cutoff_ts + 2.0:
                        pending_files += 1
                        pending_bytes += fst.st_size
            diffs.append(
                {
                    "name": name,
                    "label": STAGE_LABELS.get(name, name),
                    "total_files": total_files,
                    "backed_up_files": total_files - pending_files,
                    "pending_files": pending_files,
                    "total_bytes": total_bytes,
                    "pending_bytes": pending_bytes,
                    "synced": pending_files == 0 and (total_files == 0 or cutoff_ts is not None),
                    "last_synced_at": synced_iso,
                    "latest_mtime": datetime.fromtimestamp(latest_mtime, timezone.utc).isoformat()
                    if latest_mtime > 0
                    else None,
                }
            )

        return diffs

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
        stage_diffs = self.compute_stage_diffs(state)
        total_files = sum(d["total_files"] for d in stage_diffs)
        pending_files = sum(d["pending_files"] for d in stage_diffs)
        pending_bytes = sum(d["pending_bytes"] for d in stage_diffs)
        backed_up_files = total_files - pending_files
        last_status = "running" if running else state.get("last_status", "never")
        needs_backup = (
            not running
            and (
                pending_files > 0
                or last_status in ("never", "error")
            )
        )

        # Normalize stage list for backward compatibility with older state files
        raw_stages = state.get("stages") or []
        norm_stages: list[dict[str, Any]] = []
        for s in raw_stages:
            if not isinstance(s, dict):
                continue
            sname = str(s.get("name", ""))
            sstatus = str(s.get("status") or ("ok" if s.get("ok") else "pending"))
            norm_stages.append(
                {
                    "name": sname,
                    "label": str(s.get("label") or STAGE_LABELS.get(sname, sname)),
                    "status": sstatus,
                    "ok": bool(s.get("ok", sstatus == "ok")),
                    "duration_seconds": s.get("duration_seconds"),
                    "detail": str(s.get("detail") or ""),
                }
            )

        progress = state.get("progress")
        if running and isinstance(progress, dict) and state.get("last_run_at"):
            run_ts = _parse_iso_ts(state.get("last_run_at"))
            if run_ts is not None:
                progress = {
                    **progress,
                    "elapsed_seconds": round(max(0.0, time.time() - run_ts), 1),
                }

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
            "last_status": last_status,
            "last_error": state.get("last_error"),
            "sqlite_snapshot_bytes": state.get("sqlite_snapshot_bytes"),
            "stages": norm_stages,
            "progress": progress,
            "stage_diffs": stage_diffs,
            "total_files": total_files,
            "backed_up_files": backed_up_files,
            "pending_files": pending_files,
            "pending_bytes": pending_bytes,
            "needs_backup": needs_backup,
            "log_file": str(self.log_path),
            "schedule": schedule,
            **remote_info,
        }
