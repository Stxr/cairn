"""Offline unit tests for BackupService, macOS launchd scheduling, Web API, and Feishu /backup."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cairn.core.config import load_settings
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.lark_bot import LarkCommandRouter
from cairn.service.backup_service import LAUNCHD_LABEL, BackupService
from cairn.web.app import create_app


def _mk_runner(
    *,
    remotes: str = "gdrive:\n",
    about_json: dict[str, Any] | None = None,
    size_json: dict[str, Any] | None = None,
    launchd_loaded: list[bool] | None = None,
    fail_stage: str | None = None,
):
    recorded: list[list[str]] = []
    loaded_flag = launchd_loaded if launchd_loaded is not None else [False]

    def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        recorded.append(list(cmd))
        exe = Path(cmd[0]).name
        if exe == "rclone":
            sub = cmd[1] if len(cmd) > 1 else ""
            if sub == "listremotes":
                return subprocess.CompletedProcess(cmd, 0, stdout=remotes, stderr="")
            if sub == "about":
                payload = about_json or {
                    "total": 30 * 1024**4,
                    "used": 2048,
                    "free": 30 * 1024**4 - 2048,
                }
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if sub == "size":
                payload = size_json or {"count": 1406, "bytes": 707_000_000}
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if sub in ("copyto", "copy", "sync"):
                if fail_stage and any(fail_stage in part for part in cmd):
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="simulated upload error")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if exe == "launchctl":
            sub = cmd[1] if len(cmd) > 1 else ""
            if sub == "bootstrap":
                loaded_flag[0] = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if sub == "bootout":
                loaded_flag[0] = False
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if sub == "print":
                return subprocess.CompletedProcess(cmd, 0 if loaded_flag[0] else 113, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _run, recorded


def test_backup_service_sqlite_wal_snapshot_and_rclone_exclusions(tmp_path: Path) -> None:
    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    # Create a real WAL-mode SQLite database with active uncheckpointed data
    db_path = settings.cairn_data_dir / "cairn_state.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT);")
    conn.execute("INSERT INTO demo (val) VALUES ('live_wal_row');")
    conn.commit()

    # Seed parquet, macro, config, and reports files + a secret .env that must never be uploaded
    (settings.cairn_data_dir / "cache" / "bars" / "sample.parquet").write_bytes(b"PAR1demo")
    (settings.cairn_data_dir / "macro").mkdir(parents=True, exist_ok=True)
    (settings.cairn_data_dir / "macro" / "flows.parquet").write_bytes(b"PAR1macro")
    (settings.cairn_reports_dir / "smoke.html").write_text("<html>ok</html>", encoding="utf-8")
    (settings.cairn_home / ".env").write_text("GEMINI_API_KEY=super-secret\n", encoding="utf-8")

    runner, recorded = _mk_runner()
    svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=runner,
        launchagents_dir=tmp_path / "LaunchAgents",
        platform_name="darwin",
    )

    try:
        res = svc.run_backup(source="cli")
    finally:
        conn.close()

    assert res["ok"] is True
    assert res["sqlite_snapshot_bytes"] > 0
    assert [s["name"] for s in res["stages"]] == [
        "sqlite_snapshot",
        "config",
        "reports",
        "macro_archive",
        "market_cache",
    ]

    # Single-file copyto MUST NOT receive --exclude filter flags (rclone rejects filters on single files)
    copyto_cmds = [c for c in recorded if len(c) > 1 and c[1] == "copyto"]
    assert len(copyto_cmds) == 1
    assert "--exclude" not in copyto_cmds[0]
    assert copyto_cmds[0][3] == "gdrive:cairn-backup/data/cairn_state.sqlite"

    # Directory copy commands MUST include .env* and *secret* exclusions
    copy_cmds = [c for c in recorded if len(c) > 1 and c[1] == "copy"]
    assert len(copy_cmds) == 4
    for c in copy_cmds:
        assert ".env*" in c
        assert "*secret*" in c

    # Status reflects persisted state & remote quota when requested
    st = svc.get_status(include_remote=True)
    assert st["last_status"] == "ok"
    assert st["last_source"] == "cli"
    assert st["running"] is False
    assert st["quota_total_bytes"] == 30 * 1024**4
    assert st["backup_file_count"] == 1406


def test_backup_service_stale_lock_recovery_and_active_lock_guard(tmp_path: Path) -> None:
    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    runner, _ = _mk_runner()
    svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=runner,
        launchagents_dir=tmp_path / "LaunchAgents",
        platform_name="darwin",
    )

    # Stale PID lock is auto-cleaned
    svc.lock_path.write_text(json.dumps({"pid": 999999, "source": "cli"}), encoding="utf-8")
    assert svc.read_active_lock() is None
    assert not svc.lock_path.exists()

    # Live current-process lock blocks overlapping run_backup
    svc.lock_path.write_text(json.dumps({"pid": os.getpid(), "source": "launchd"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="已有备份任务正在运行"):
        svc.run_backup(source="web")
    svc.lock_path.unlink()


def test_backup_service_launchd_6h_schedule(tmp_path: Path) -> None:
    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    runner, recorded = _mk_runner()
    la_dir = tmp_path / "LaunchAgents"
    svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=runner,
        launchagents_dir=la_dir,
        platform_name="darwin",
    )

    with pytest.raises(ValueError, match="定时同步间隔仅支持"):
        svc.configure_schedule(enabled=True, interval_hours=5)

    sched = svc.configure_schedule(enabled=True, interval_hours=6)
    assert sched["enabled"] is True
    assert sched["interval_hours"] == 6
    assert svc.plist_path.is_file()

    with open(svc.plist_path, "rb") as f:
        plist = plistlib.load(f)
    assert plist["Label"] == LAUNCHD_LABEL
    assert plist["StartInterval"] == 6 * 3600
    assert "/opt/homebrew/bin" in plist["EnvironmentVariables"]["PATH"]
    assert "--source" in plist["ProgramArguments"]
    assert "launchd" in plist["ProgramArguments"]

    disabled = svc.configure_schedule(enabled=False)
    assert disabled["enabled"] is False
    assert not svc.plist_path.exists()
    assert any(c[:2] == ["launchctl", "bootout"] for c in recorded)


def test_web_api_and_feishu_backup_endpoints(tmp_path: Path) -> None:
    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, db)
    runner, _ = _mk_runner()
    backup_svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=runner,
        launchagents_dir=tmp_path / "LaunchAgents",
        platform_name="darwin",
    )

    app = create_app(
        settings=settings,
        state_db=db,
        store=store,
        backup_service=backup_svc,
    )
    client = TestClient(app)

    r_status = client.get("/api/backup/status?include_remote=true")
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["remote_configured"] is True
    assert body["quota_total_bytes"] == 30 * 1024**4

    r_sched = client.post("/api/backup/schedule", json={"enabled": True, "interval_hours": 6})
    assert r_sched.status_code == 200
    assert r_sched.json()["schedule"]["enabled"] is True
    assert r_sched.json()["schedule"]["interval_hours"] == 6

    r_run = client.post("/api/backup/run", json={"background": False})
    assert r_run.status_code == 200
    assert r_run.json()["ok"] is True

    # Feishu LarkCommandRouter /backup text & card actions
    router = LarkCommandRouter(
        state_db=db,
        store=store,
        quota_budget=380,
        backup_status_provider=backup_svc.get_status,
        backup_runner=lambda source="feishu": backup_svc.start_backup_background(source=source),
        backup_scheduler=backup_svc.configure_schedule,
    )
    import asyncio

    card_status = asyncio.run(router.handle_text_command("/backup"))
    assert card_status is not None
    assert "Google Drive" in card_status["header"]["title"]["content"]

    card_sched_off = asyncio.run(router.handle_text_command("/backup schedule off"))
    assert card_sched_off is not None
    assert backup_svc.get_schedule_status()["enabled"] is False

    toast_type, toast_msg, updated_card = asyncio.run(
        router.handle_card_action({"action": "backup_toggle_schedule"})
    )
    assert toast_type == "success"
    assert "每 6 小时" in toast_msg
    assert updated_card is not None
    assert backup_svc.get_schedule_status()["enabled"] is True


def test_backup_stage_diffs_and_progress_lifecycle(tmp_path: Path) -> None:
    """Verify per-scope backed-up vs pending diff detection and stage progress reporting."""
    import os
    import time

    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    (settings.cairn_data_dir / "cache").mkdir(parents=True, exist_ok=True)
    cache_file = settings.cairn_data_dir / "cache" / "sample.parquet"
    cache_file.write_bytes(b"parquet-v1")
    (settings.cairn_data_dir / "macro").mkdir(parents=True, exist_ok=True)
    macro_file = settings.cairn_data_dir / "macro" / "macro.parquet"
    macro_file.write_bytes(b"macro-v1")

    runner, _ = _mk_runner()
    svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=runner,
        launchagents_dir=tmp_path / "LaunchAgents",
        platform_name="darwin",
    )

    # Before first backup: everything is pending -> needs_backup = True
    st0 = svc.get_status()
    assert st0["needs_backup"] is True
    assert st0["pending_files"] >= 3
    by_name0 = {d["name"]: d for d in st0["stage_diffs"]}
    assert by_name0["market_cache"]["synced"] is False
    assert by_name0["macro_archive"]["synced"] is False

    # After backup completes: progress=100%, all stages ok, needs_backup=False
    res = svc.run_backup(source="web")
    assert res["ok"] is True
    assert res["progress"]["percent"] == 100
    assert all(s["status"] == "ok" for s in res["stages"])

    st1 = svc.get_status()
    assert st1["needs_backup"] is False
    assert st1["pending_files"] == 0
    assert st1["progress"]["percent"] == 100
    by_name1 = {d["name"]: d for d in st1["stage_diffs"]}
    assert by_name1["market_cache"]["synced"] is True
    assert by_name1["macro_archive"]["synced"] is True

    # Touching a new file in market_cache flips ONLY market_cache to pending
    new_cache_file = settings.cairn_data_dir / "cache" / "new_bar.parquet"
    new_cache_file.write_bytes(b"parquet-new")
    future_ts = time.time() + 10.0
    os.utime(new_cache_file, (future_ts, future_ts))

    st2 = svc.get_status()
    assert st2["needs_backup"] is True
    assert st2["pending_files"] == 1
    by_name2 = {d["name"]: d for d in st2["stage_diffs"]}
    assert by_name2["market_cache"]["synced"] is False
    assert by_name2["market_cache"]["pending_files"] == 1
    assert by_name2["macro_archive"]["synced"] is True


def test_backup_timeout_marks_stage_error_preserves_lightweight_stages_and_finishes_job_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout on heavy market_cache must not starve config/reports/macro, must mark stage error,
    and CLI `cairn backup run` must always finalize `job_runs` as `failed` (never stuck `running`)."""
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app
    from cairn.data.ops_log import OpsLogDatabase

    settings = load_settings(home=tmp_path)
    settings.ensure_dirs()
    StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    (settings.cairn_data_dir / "cache" / "bars").mkdir(parents=True, exist_ok=True)
    (settings.cairn_data_dir / "cache" / "bars" / "a.parquet").write_bytes(b"PAR1")
    (settings.cairn_data_dir / "macro").mkdir(parents=True, exist_ok=True)
    (settings.cairn_data_dir / "macro" / "m.parquet").write_bytes(b"PAR1")
    (settings.cairn_reports_dir / "r.html").write_text("ok", encoding="utf-8")

    timeouts_seen: dict[str, float] = {}

    def _timeout_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        exe = Path(cmd[0]).name
        if exe == "rclone":
            sub = cmd[1] if len(cmd) > 1 else ""
            if sub == "listremotes":
                return subprocess.CompletedProcess(cmd, 0, stdout="gdrive:\n", stderr="")
            if sub in ("copyto", "copy", "sync"):
                dst = cmd[3]
                timeouts_seen[dst] = timeout
                if dst.endswith("/data/cache"):
                    raise subprocess.TimeoutExpired(cmd, timeout)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    svc = BackupService(
        settings,
        rclone_bin="/opt/homebrew/bin/rclone",
        command_runner=_timeout_runner,
        launchagents_dir=tmp_path / "LaunchAgents",
        platform_name="darwin",
    )

    with pytest.raises(RuntimeError, match="同步 market_cache 超时"):
        svc.run_backup(source="launchd")

    # market_cache gets the 4h catchup timeout (14400s), and earlier lightweight stages finished first
    assert timeouts_seen["gdrive:cairn-backup/data/cache"] == 14400.0
    st = svc.get_status(include_remote=False)
    assert st["last_status"] == "error"
    assert st["running"] is False
    by_stage = {s["name"]: s for s in st["stages"]}
    assert by_stage["sqlite_snapshot"]["status"] == "ok"
    assert by_stage["config"]["status"] == "ok"
    assert by_stage["reports"]["status"] == "ok"
    assert by_stage["macro_archive"]["status"] == "ok"
    assert by_stage["market_cache"]["status"] == "error"

    # CLI `cairn backup run` must catch even unexpected exceptions (e.g. raw TimeoutExpired)
    # and finalize the `gdrive_backup` row in cairn_ops.sqlite as `failed` + log `ops_backup` error.
    def _boom_run_backup(self: BackupService, **_kwargs: Any) -> dict[str, Any]:
        raise subprocess.TimeoutExpired(["rclone", "copy"], 14400.0)

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    monkeypatch.setattr(BackupService, "run_backup", _boom_run_backup)

    runner = CliRunner()
    cli_res = runner.invoke(cli_app, ["backup", "run", "--source", "cli", "--no-alert"])
    assert cli_res.exit_code == 1

    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    runs = ops_db.list_job_runs(job_name="gdrive_backup", limit=5)
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["finished_at"] is not None
    assert "timed out" in runs[0]["error_message"]

    errs = ops_db.list_api_errors(source="ops_backup", limit=5)
    assert len(errs) == 1
    assert errs[0]["error_type"] == "TimeoutExpired"

