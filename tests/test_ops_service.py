"""Offline unit tests for OpsLogDatabase job_runs/hotspots, OpsService 15-retry + Feishu alerting, and launchd KeepAlive."""

from __future__ import annotations

import asyncio
import plistlib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from cairn.core.config import CairnSettings, MarketGroupConfig, SymbolEntry, UniverseConfig, save_universe
from cairn.core.errors import AuthRequiredError
from cairn.core.models import Bar, Market, Period, TradeSessionFilter
from cairn.data.integrity import (
    CN_FULL_MINUTES,
    US_HALF_MINUTES,
    detect_symbol_intraday_gaps,
)
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import SyncReport
from cairn.live.daemon import DAEMON_LAUNCHD_LABEL, DaemonManager, DaemonTarget
from cairn.notify.cards import build_ops_alert_card
from cairn.service.auth_service import AuthService
from cairn.service.data_sync_service import DataSource, DataSyncService
from cairn.service.ops_service import (
    CATALOG_SYNC_LABEL,
    DAILY_APAC_LABEL,
    DAILY_GAP_CHECK_LABEL,
    DAILY_US_LABEL,
    OpsService,
    RetryExhaustedError,
    is_non_retryable_error,
    retry_async,
)


async def _noop_sleep(_seconds: float) -> None:
    return None


class _FakeLarkNotifier:
    def __init__(self, *, should_succeed: bool = True) -> None:
        self.should_succeed = should_succeed
        self.sent_cards: list[dict[str, Any]] = []
        self.last_error: str = ""

    async def send_card(self, card: dict[str, Any]) -> bool:
        self.sent_cards.append(card)
        if not self.should_succeed:
            self.last_error = "mock feishu send failed"
        return self.should_succeed


class _FakeDataSyncService:
    def __init__(self, behavior: dict[tuple[str, str], Any]) -> None:
        self.behavior = behavior
        self.calls: dict[tuple[str, str], int] = {}

    async def get_longbridge_syncer(self, *, allow_interactive_oauth: bool = False):
        class _LB:
            async def sync_static_info(self, symbols: list[str]):
                return []

        return _LB()

    async def sync_symbol(
        self,
        *,
        symbol: str,
        period: Period,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        force_refresh: bool = False,
        source: DataSource = DataSource.AUTO,
        allow_interactive_oauth: bool = False,
        sync_metadata: bool = True,
    ) -> SyncReport:
        key = (symbol.upper(), period.value)
        count = self.calls.get(key, 0) + 1
        self.calls[key] = count
        action = self.behavior.get(key)
        if callable(action):
            return action(count, source)
        if isinstance(action, Exception):
            raise action
        return SyncReport(
            symbol=symbol.upper(),
            period=period,
            session=session,
            fetched_bars=12,
            total_cached_bars=500,
            api_calls=1,
            cache_hit_only=False,
            new_quota_consumed=False,
            note="ok",
            source=source.value,
        )


def _make_ops_env(tmp_path: Path):
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_FEISHU_APP_ID="",
        CAIRN_FEISHU_APP_SECRET="",
        CAIRN_FEISHU_RECEIVE_ID="",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    auth_svc = AuthService(settings=settings, state_db=state_db, store=store)

    uni = UniverseConfig(
        markets={
            Market.HK: MarketGroupConfig(
                execution="auto",
                session=TradeSessionFilter.INTRADAY,
                symbols=[SymbolEntry(symbol="700.HK", name="腾讯控股")],
            ),
            Market.US: MarketGroupConfig(
                execution="auto",
                session=TradeSessionFilter.INTRADAY,
                symbols=[SymbolEntry(symbol="AAPL.US", name="Apple")],
            ),
            Market.CN: MarketGroupConfig(
                execution="signal_only",
                session=TradeSessionFilter.INTRADAY,
                symbols=[SymbolEntry(symbol="600519.SH", name="贵州茅台")],
            ),
        }
    )
    save_universe(uni, settings.universe_file)
    return settings, state_db, store, ops_db, auth_svc


def test_ops_log_job_runs_hotspots_and_report(tmp_path: Path) -> None:
    ops_db = OpsLogDatabase(tmp_path / "cairn_ops.sqlite", default_retention_days=30)

    # Record repeated + single errors + stale error
    for _ in range(4):
        ops_db.record_api_error(
            source="ops_sync",
            endpoint="700.HK:1m",
            error_type="TimeoutError",
            message="upstream timeout",
        )
    ops_db.record_api_error(
        source="ops_backup",
        endpoint="gdrive:cairn-backup",
        error_type="RuntimeError",
        message="network unreachable",
    )
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    ops_db.record_api_error(
        source="ops_sync",
        endpoint="OLD:1m",
        error_type="TimeoutError",
        message="stale",
        created_at=old_ts,
    )

    run_id = ops_db.start_job_run(job_name="daily_sync:cn,hk", trigger_source="launchd", total_items=4)
    ops_db.finish_job_run(
        run_id,
        status="partial_failed",
        succeeded_items=3,
        failed_items=1,
        retries_total=15,
        alert_sent=True,
        summary="3/4 ok, 1 failed",
        error_message="upstream timeout",
        duration_seconds=12.4,
    )
    old_run_id = ops_db.start_job_run(
        job_name="daily_sync:us",
        trigger_source="launchd",
        total_items=2,
        started_at=old_ts,
    )
    ops_db.finish_job_run(old_run_id, status="ok", succeeded_items=2, failed_items=0)

    pruned = ops_db.prune_old_errors(retention_days=30)
    assert pruned == 1
    assert len(ops_db.list_job_runs()) == 1

    report = ops_db.get_ops_report(hours=24)
    assert report["window_error_count"] == 5
    assert report["hotspots"][0]["endpoint"] == "700.HK:1m"
    assert report["hotspots"][0]["count"] == 4
    assert len(report["latest_by_job"]) == 1
    assert report["latest_by_job"][0]["alert_sent"] is True


def test_retry_async_recovers_within_15_and_exhausts_at_15() -> None:
    # 1) Recovers on 4th attempt (3 retries)
    attempts = {"n": 0}

    async def _flaky():
        attempts["n"] += 1
        if attempts["n"] < 4:
            raise TimeoutError("transient timeout")
        return "recovered"

    val, retries_used = asyncio.run(retry_async(_flaky, max_retries=15, sleep_fn=_noop_sleep))
    assert val == "recovered"
    assert retries_used == 3

    # 2) Exhausts all 15 retries -> 16 total attempts
    always_calls = {"n": 0}

    async def _always_fail():
        always_calls["n"] += 1
        raise ConnectionError("network down")

    with pytest.raises(RetryExhaustedError) as exc_info:
        asyncio.run(retry_async(_always_fail, max_retries=15, sleep_fn=_noop_sleep))
    assert always_calls["n"] == 16
    assert exc_info.value.retries_used == 15
    assert exc_info.value.non_retryable is False

    # 3) Non-retryable error fast-fails on attempt 1 without burning 15 retries
    auth_calls = {"n": 0}

    async def _auth_fail():
        auth_calls["n"] += 1
        raise AuthRequiredError("token expired")

    with pytest.raises(RetryExhaustedError) as auth_exc:
        asyncio.run(retry_async(_auth_fail, max_retries=15, sleep_fn=_noop_sleep))
    assert auth_calls["n"] == 1
    assert auth_exc.value.non_retryable is True
    assert is_non_retryable_error(QuotaBudgetExceededError("301607")) is True


def test_ops_daily_sync_retries_15_logs_to_ops_sqlite_and_alerts_feishu(tmp_path: Path) -> None:
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    fake_lark = _FakeLarkNotifier(should_succeed=True)

    # 600519.SH 1m recovers after 2 retries (no alert), 700.HK 1m fails all 15 retries -> logs + alerts!
    def _cn_flaky(attempt: int, source: DataSource) -> SyncReport:
        assert source == DataSource.LONGBRIDGE
        if attempt <= 2:
            raise TimeoutError("temporary timeout")
        return SyncReport(
            symbol="600519.SH",
            period=Period.MIN_1,
            session=TradeSessionFilter.INTRADAY,
            fetched_bars=240,
            total_cached_bars=240,
            api_calls=1,
            cache_hit_only=False,
            new_quota_consumed=False,
            source="longbridge",
        )

    fake_sync = _FakeDataSyncService(
        {
            ("600519.SH", "1m"): _cn_flaky,
            ("700.HK", "1m"): RuntimeError("upstream 502 bad gateway"),
        }
    )

    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=fake_sync,  # type: ignore[arg-type]
        lark_notifier=fake_lark,  # type: ignore[arg-type]
        sleep_fn=_noop_sleep,
    )

    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.MIN_1, Period.DAY),
            source=DataSource.LONGBRIDGE,
            max_retries=15,
            trigger_source="launchd",
            alert_on_failure=True,
        )
    )

    assert res["status"] == "partial_failed"
    assert res["ok"] is False
    assert res["total_items"] == 4
    assert res["succeeded_items"] == 3
    assert res["failed_count"] == 1
    # 2 retries recovered on 600519.SH + 15 main retries + 3 tail-pass attempts on 700.HK (total 19 attempts = 18 retries)
    assert res["retries_total"] == 20
    assert fake_sync.calls[("700.HK", "1m")] == 19
    assert fake_sync.calls[("600519.SH", "1m")] == 3
    assert res["alert_sent"] is True

    # Verify Feishu Card 2.0 alert dispatched
    assert len(fake_lark.sent_cards) == 1
    card = fake_lark.sent_cards[0]
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "red"

    # Verify failure persisted in isolated cairn_ops.sqlite
    errors = ops_db.list_api_errors(source="ops_sync")
    assert len(errors) == 1
    assert errors[0]["endpoint"] == "700.HK:1m"
    assert errors[0]["context"]["retries_used"] == 18
    assert errors[0]["context"]["attempts"] == 19
    assert errors[0]["context"]["tail_recovery_attempted"] is True

    runs = ops_db.list_job_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "partial_failed"
    assert runs[0]["alert_sent"] is True


def test_ops_alert_card_builder_and_launchd_schedule_installer(tmp_path: Path) -> None:
    card = build_ops_alert_card(
        title="Cairn 数据同步告警",
        job_name="daily_sync:cn,hk",
        summary="1/378 失败",
        failed_items=[{"target": "700.HK (1m)", "attempts": 16, "error": "timeout"}],
        total_items=378,
        failed_count=1,
        max_retries=15,
        retries_total=15,
    )
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "red"

    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    commands: list[list[str]] = []

    def _fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="pid = 12345\n", stderr="")

    la_dir = tmp_path / "LaunchAgents"
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        command_runner=_fake_runner,
        launchagents_dir=la_dir,
        platform_name="darwin",
    )

    installed = ops_svc.install_schedules(apac_hm=(16, 45), us_hm=(6, 45), gap_check_hm=(7, 30), max_retries=15)
    assert len(installed) == 4
    for lbl in (DAILY_APAC_LABEL, DAILY_US_LABEL, DAILY_GAP_CHECK_LABEL, CATALOG_SYNC_LABEL):
        plist_file = la_dir / f"{lbl}.plist"
        assert plist_file.is_file()
        with open(plist_file, "rb") as fp:
            pdata = plistlib.load(fp)
        assert pdata["Label"] == lbl
        assert pdata["RunAtLoad"] is False
        assert pdata["KeepAlive"] is False
        assert "StartCalendarInterval" in pdata

    statuses = ops_svc.get_schedules_status()
    assert all(s["installed"] and s["loaded"] for s in statuses)

    removed = ops_svc.uninstall_schedules()
    assert set(removed) == {DAILY_APAC_LABEL, DAILY_US_LABEL, DAILY_GAP_CHECK_LABEL, CATALOG_SYNC_LABEL}
    assert not any((la_dir / f"{lbl}.plist").exists() for lbl in removed)


def test_daemon_launchd_keepalive_install_and_uninstall(tmp_path: Path) -> None:
    mgr = DaemonManager(
        state_file=tmp_path / "data" / "daemon.json",
        log_file=tmp_path / "logs" / "cairn-daemon.log",
        work_dir=tmp_path,
    )
    la_dir = tmp_path / "LaunchAgents"
    calls: list[list[str]] = []

    def _fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="state = running\n\tpid = 43210\n", stderr="")

    st = mgr.install_launchd_agent(
        target=DaemonTarget.ALL,
        mode="signal_only",
        host="127.0.0.1",
        port=8787,
        cairn_home=tmp_path,
        launchagents_dir=la_dir,
        runner=_fake_runner,
        platform_name="darwin",
    )
    assert st["installed"] is True
    assert st["loaded"] is True
    assert st["pid"] == 43210

    plist_path = la_dir / f"{DAEMON_LAUNCHD_LABEL}.plist"
    with open(plist_path, "rb") as fp:
        pdata = plistlib.load(fp)
    assert pdata["Label"] == DAEMON_LAUNCHD_LABEL
    assert pdata["RunAtLoad"] is True
    assert pdata["KeepAlive"] is True
    assert pdata["ThrottleInterval"] == 15
    assert "--auto-monitor" in pdata["ProgramArguments"]

    restarted = mgr.restart_launchd_agent(
        launchagents_dir=la_dir,
        runner=_fake_runner,
        platform_name="darwin",
    )
    assert restarted["loaded"] is True
    assert any("kickstart" in c for c in calls)

    uninstalled = mgr.uninstall_launchd_agent(
        launchagents_dir=la_dir,
        runner=_fake_runner,
        platform_name="darwin",
    )
    assert uninstalled["installed"] is False
    assert not plist_path.exists()


def _make_cn_day_bars(symbol: str, year: int, month: int, day: int, skip_hm: set[tuple[int, int]]) -> list[Bar]:
    tz = MARKET_TIMEZONES[Market.CN]
    bars: list[Bar] = []
    for h, m in CN_FULL_MINUTES:
        if (h, m) in skip_hm:
            continue
        ts_utc = datetime(year, month, day, h, m, 0, tzinfo=tz).astimezone(timezone.utc)
        bars.append(
            Bar(
                symbol=symbol,
                market=Market.CN,
                period=Period.MIN_1,
                timestamp=ts_utc,
                open=100.0,
                high=101.0,
                low=99.5,
                close=100.5,
                volume=1000,
                raw_volume=10,
                turnover=100_500.0,
            )
        )
    return bars


def test_integrity_gap_detection_handles_outages_half_days_and_missing_days() -> None:
    cn_tz = MARKET_TIMEZONES[Market.CN]
    us_tz = MARKET_TIMEZONES[Market.US]
    ref_now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)

    # 1) CN stock missing 2 scattered bars + a 10-minute power outage window on 2026-11-25,
    #    and completely missing trading day 2026-11-26 while peers traded on 11-25/26/27.
    skip = {(11, 0), (14, 30), *{(10, m) for m in range(10, 20)}}
    ts_25 = [datetime(2026, 11, 25, h, m, 0, tzinfo=cn_tz).astimezone(timezone.utc) for h, m in CN_FULL_MINUTES if (h, m) not in skip]
    ts_27 = [datetime(2026, 11, 27, h, m, 0, tzinfo=cn_tz).astimezone(timezone.utc) for h, m in CN_FULL_MINUTES]
    peer_cal = {
        datetime(2026, 11, 25).date(): (15, 0),
        datetime(2026, 11, 26).date(): (15, 0),
        datetime(2026, 11, 27).date(): (15, 0),
    }
    gaps = detect_symbol_intraday_gaps(
        symbol="600519.SH",
        market=Market.CN,
        timestamps_utc=ts_25 + ts_27,
        lookback_days=14,
        now_utc=ref_now,
        peer_trading_days=peer_cal,
    )
    assert len(gaps) == 4
    kinds_and_spans = [(g.trade_date, g.kind, g.start_local, g.end_local, g.missing_minutes) for g in gaps]
    assert ("2026-11-25", "intraday_gap", "10:10", "10:19", 10) in kinds_and_spans
    assert ("2026-11-25", "intraday_gap", "11:00", "11:00", 1) in kinds_and_spans
    assert ("2026-11-25", "intraday_gap", "14:30", "14:30", 1) in kinds_and_spans
    assert ("2026-11-26", "missing_day", "09:30", "15:00", 241) in kinds_and_spans

    # 2) US Black Friday half-day (2026-11-27, 09:30..12:59, 210 bars) must NOT be flagged as missing afternoon!
    us_ts = [datetime(2026, 11, 27, h, m, 0, tzinfo=us_tz).astimezone(timezone.utc) for h, m in US_HALF_MINUTES]
    us_gaps = detect_symbol_intraday_gaps(
        symbol="AAPL.US",
        market=Market.US,
        timestamps_utc=us_ts,
        lookback_days=14,
        now_utc=ref_now,
        peer_trading_days={datetime(2026, 11, 27).date(): (12, 59)},
    )
    assert us_gaps == []


def test_data_sync_service_and_ops_service_repair_gaps_and_mark_verified_empty(tmp_path: Path) -> None:
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)

    # Seed 600519.SH with two gaps on 2026-11-25:
    # - 10:15..10:17 (3 bars): genuine power outage -> fake upstream returns these 3 bars (healed!)
    # - 14:30 (1 bar): genuinely zero-trade upstream -> fake upstream returns empty -> marked verified_gap!
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).astimezone(MARKET_TIMEZONES[Market.CN]).date()
    outage_hms = {(10, 15), (10, 16), (10, 17)}
    zero_vol_hms = {(14, 30)}
    initial_bars = _make_cn_day_bars(
        "600519.SH",
        yesterday.year,
        yesterday.month,
        yesterday.day,
        skip_hm=outage_hms | zero_vol_hms,
    )
    store.save_bars(initial_bars, session=TradeSessionFilter.INTRADAY)

    # Build a fake HistorySyncer with sync_range that returns the 3 outage bars but NOT 14:30
    range_calls: list[tuple[str, datetime, datetime]] = []

    class _FakeRepairSyncer:
        async def sync_range(
            self,
            *,
            symbol: str,
            period: Period,
            start_dt: datetime,
            end_dt: datetime,
            session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        ) -> SyncReport:
            range_calls.append((symbol, start_dt, end_dt))
            tz = MARKET_TIMEZONES[Market.CN]
            healed = [
                Bar(
                    symbol=symbol,
                    market=Market.CN,
                    period=Period.MIN_1,
                    timestamp=datetime(yesterday.year, yesterday.month, yesterday.day, h, m, 0, tzinfo=tz).astimezone(
                        timezone.utc
                    ),
                    open=100.0,
                    high=101.0,
                    low=99.5,
                    close=100.5,
                    volume=1000,
                    raw_volume=10,
                    turnover=100_500.0,
                )
                for h, m in sorted(outage_hms)
            ]
            total = store.save_bars(healed, session=session)
            return SyncReport(
                symbol=symbol,
                period=period,
                session=session,
                fetched_bars=len(healed),
                total_cached_bars=total,
                api_calls=1,
                cache_hit_only=False,
                new_quota_consumed=False,
                note="repaired",
            )

    async def _syncer_factory():
        return _FakeRepairSyncer()

    data_sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        universe_path=settings.universe_file,
        syncer_factory=_syncer_factory,  # type: ignore[arg-type]
    )
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=data_sync_svc,
        sleep_fn=_noop_sleep,
    )

    # First run: detects 2 gaps, repairs in ONE merged API call (3 bars added, 1 gap verified_empty)
    res1 = asyncio.run(
        ops_svc.run_gap_repair(
            symbols=["600519.SH"],
            lookback_days=7,
            max_retries=15,
            trigger_source="launchd",
        )
    )
    assert res1["ok"] is True
    assert res1["gaps_detected"] == 2
    assert res1["clusters_total"] == 1
    assert len(range_calls) == 1  # merged same-day gaps into 1 API call!
    assert res1["bars_added"] == 3
    assert res1["repaired_gaps"] == 1
    assert res1["verified_empty_gaps"] == 1
    assert ops_db.count_verified_gaps() == 1

    # Second run: 0 gaps detected, 0 API calls (healed outage + remembered verified_empty!)
    res2 = asyncio.run(
        ops_svc.run_gap_repair(
            symbols=["600519.SH"],
            lookback_days=7,
            max_retries=15,
            trigger_source="launchd",
        )
    )
    assert res2["ok"] is True
    assert res2["gaps_detected"] == 0
    assert len(range_calls) == 1
    assert data_sync_svc.get_status()["integrity"]["verified_gaps_count"] == 1


def test_web_api_ops_report_and_gaps_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from cairn.web.app import create_app

    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).astimezone(MARKET_TIMEZONES[Market.CN]).date()
    store.save_bars(
        _make_cn_day_bars("600519.SH", yesterday.year, yesterday.month, yesterday.day, skip_hm={(11, 0)}),
        session=TradeSessionFilter.INTRADAY,
    )
    ops_db.record_api_error(
        source="ops_sync",
        endpoint="600519.SH:1m",
        error_type="TimeoutError",
        message="mock timeout",
    )

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        ops_log_db=ops_db,
        universe_path=settings.universe_file,
        strategies_path=settings.strategies_file,
        auth_service=auth_svc,
    )
    with TestClient(app) as client:
        rep = client.get("/api/ops/report?hours=24")
        assert rep.status_code == 200
        body = rep.json()
        assert body["window_error_count"] == 1
        assert "daemon" in body and "schedules" in body and "backup" in body

        gaps = client.get("/api/ops/gaps?lookback_days=7&market=CN")
        assert gaps.status_code == 200
        gbody = gaps.json()
        assert gbody["total_gaps"] == 1
        assert gbody["gaps"][0]["symbol"] == "600519.SH"
        assert gbody["gaps"][0]["name"] == "贵州茅台"
        assert gbody["gaps"][0]["start_local"] == "11:00"


def test_ops_precheck_skips_isolated_timeout_and_triggers_on_frequent_error(
    tmp_path: Path, monkeypatch
) -> None:
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    ops_db = OpsLogDatabase(tmp_path / "data" / "cairn_ops.sqlite")

    # Mock healthy daemon + healthy local web probe
    class _HealthyMgr:
        def get_launchd_status(self):
            return {"loaded": True, "pid": 1234}

        def status(self, *, clean_stale: bool = False):
            return type("St", (), {"running": True, "state": None})()

    monkeypatch.setattr("cairn.cli.main._build_daemon_manager", lambda settings=None: (settings, _HealthyMgr()))
    monkeypatch.setattr(
        "cairn.cli.main.probe_local_cairn_web",
        lambda host="127.0.0.1", port=8787: {"url": "http://127.0.0.1:8787"},
    )

    runner = CliRunner()

    # 1) Single isolated transient timeout -> exit 1 (skip waking Orca agent)
    ops_db.record_api_error(
        source="global_markets",
        endpoint="eastmoney:quote",
        error_type="ReadTimeout",
        message="request timed out",
    )
    res_skip = runner.invoke(cli_app, ["ops", "precheck", "--hours", "24", "--min-repeat", "3"])
    assert res_skip.exit_code == 1, res_skip.output

    # 2) Same timeout happens 3 times (frequent!) -> exit 0 (trigger Orca agent!)
    for _ in range(2):
        ops_db.record_api_error(
            source="global_markets",
            endpoint="eastmoney:quote",
            error_type="ReadTimeout",
            message="request timed out",
        )
    res_trigger = runner.invoke(cli_app, ["ops", "precheck", "--hours", "24", "--min-repeat", "3"])
    assert res_trigger.exit_code == 0, res_trigger.output
    assert "ANOMALY_DETECTED" in res_trigger.output


def test_ops_report_cli_treats_launchd_daemon_as_running(tmp_path: Path, monkeypatch) -> None:
    import json
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))

    class _LaunchdOnlyMgr:
        def get_launchd_status(self):
            return {"supported": True, "label": "com.cairn.daemon", "installed": True, "loaded": True, "pid": 43210}

        def status(self, *, clean_stale: bool = False):
            return type("St", (), {"running": False, "state": None})()

    monkeypatch.setattr("cairn.cli.main._build_daemon_manager", lambda settings=None: (settings, _LaunchdOnlyMgr()))

    runner = CliRunner()
    res = runner.invoke(cli_app, ["ops", "report", "--hours", "24", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["daemon"]["running"] is True
    assert payload["daemon"]["launchd"]["pid"] == 43210


def test_background_sync_decoupled_from_trimmed_watchlist(tmp_path: Path) -> None:
    from cairn.service.data_sync_service import (
        resolve_background_sync_targets,
        resolve_day_only_cn_targets,
        summarize_background_sync_corpus,
    )

    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    # Trim universe.yaml to only 2 focused watchlist symbols (as used on LiveMonitorView)
    settings.universe_file.write_text(
        "defaults:\n  default_period: 1m\nmarkets:\n  US:\n    symbols:\n      - symbol: ANT.US\n"
        "  CN:\n    symbols:\n      - symbol: 159915.SZ\n",
        encoding="utf-8",
    )
    # Seed cached 1m corpus + 1 day-only CN ETF + 1 enabled D1 macro strategy (GLD.US)
    t_early = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc)
    for sym in ("700.HK", "AAPL.US", "600519.SH"):
        state_db.upsert_sync_coverage(
            symbol=sym,
            period="1m",
            session="intraday",
            earliest_ts=t_early,
            latest_ts=t_late,
            bar_count=1000,
        )
    state_db.upsert_sync_coverage(
        symbol="511010.SH",
        period="day",
        session="intraday",
        earliest_ts=datetime(2020, 1, 2, 0, 0, tzinfo=timezone.utc),
        latest_ts=datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc),
        bar_count=1500,
    )
    state_db.upsert_monitor_strategy(
        name="gold_macro_gld_d1",
        strategy_type="gold_macro_all_weather",
        enabled=True,
        period="day",
        symbols=["GLD.US"],
        params={},
    )

    targets = resolve_background_sync_targets(state_db, settings.universe_file)
    target_syms = [s for s, _, _ in targets]
    assert set(target_syms) == {"ANT.US", "159915.SZ", "GLD.US", "700.HK", "AAPL.US", "600519.SH"}
    assert "511010.SH" not in target_syms

    day_only = resolve_day_only_cn_targets(state_db, exclude_symbols=set(target_syms))
    assert day_only == ["511010.SH"]

    summary = summarize_background_sync_corpus(state_db, settings.universe_file, quota_budget=390)
    assert summary["watchlist_count"] == 2
    assert summary["total_symbols"] == 6
    assert summary["cached_1m_count"] == 3
    assert summary["strategy_count"] == 1
    assert summary["day_only_tushare_count"] == 1
    assert summary["decoupled_from_watchlist"] is True

    # Run daily_sync for CN,HK with Tushare enabled -> syncs 159915.SZ, 600519.SH, 700.HK (1m+day)
    # PLUS 511010.SH (day via Tushare, 0 Longbridge quota)!
    seen_sources: dict[tuple[str, str], DataSource] = {}

    class _RecordingFakeSync(_FakeDataSyncService):
        is_tushare_configured = True

        async def sync_symbol(self, *, symbol: str, period: Period, source: DataSource = DataSource.AUTO, **kwargs):
            seen_sources[(symbol, period.value)] = source
            return await super().sync_symbol(symbol=symbol, period=period, source=source, **kwargs)

    fake_sync = _RecordingFakeSync({})
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=fake_sync,  # type: ignore[arg-type]
        sleep_fn=_noop_sleep,
    )
    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.MIN_1, Period.DAY),
            source=DataSource.LONGBRIDGE,
            trigger_source="launchd",
            alert_on_failure=False,
        )
    )
    assert res["ok"] is True
    assert res["total_items"] == 7  # 3 symbols * 2 periods + 1 day-only Tushare ETF
    assert seen_sources[("600519.SH", "1m")] == DataSource.LONGBRIDGE
    assert seen_sources[("700.HK", "1m")] == DataSource.LONGBRIDGE
    assert seen_sources[("159915.SZ", "1m")] == DataSource.LONGBRIDGE
    assert seen_sources[("511010.SH", "day")] == DataSource.TUSHARE
    assert ("511010.SH", "1m") not in seen_sources


def test_ops_daily_sync_short_circuits_tushare_auth_error_without_retries_or_macro_starvation(
    tmp_path: Path,
) -> None:
    from cairn.data.tushare import TushareAuthError

    # 1) TushareAuthError must be non-retryable so retry_async never burns backoff retries
    auth_err = TushareAuthError("Tushare daily 鉴权失败 (code=-1): 您的token已失效: ***")
    assert is_non_retryable_error(auth_err) is True
    assert is_non_retryable_error(RuntimeError("您的token已失效")) is True

    retry_calls = {"n": 0}

    async def _fail_ts_auth() -> None:
        retry_calls["n"] += 1
        raise auth_err

    with pytest.raises(RetryExhaustedError) as exc_info:
        asyncio.run(retry_async(_fail_ts_auth, max_retries=5, sleep_fn=_noop_sleep))
    assert retry_calls["n"] == 1
    assert exc_info.value.retries_used == 0
    assert exc_info.value.non_retryable is True

    # 2) Stage 3 day-only CN loop must abort after 1st TushareAuthError, record 1 error, and still run free macro refresh
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    t0 = datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    day_only_syms = ["000001.SZ", "000002.SZ", "300001.SZ", "511010.SH"]
    for sym in day_only_syms:
        state_db.upsert_sync_coverage(
            symbol=sym,
            period="day",
            session="intraday",
            earliest_ts=t0,
            latest_ts=t1,
            bar_count=500,
        )

    tushare_calls: list[str] = []
    macro_calls: list[dict[str, Any]] = []

    class _ExpiredTushareSync(_FakeDataSyncService):
        is_tushare_configured = True

        async def sync_symbol(self, *, symbol: str, period: Period, source: DataSource = DataSource.AUTO, **kwargs):
            if source == DataSource.TUSHARE:
                tushare_calls.append(symbol)
                raise auth_err
            return await super().sync_symbol(symbol=symbol, period=period, source=source, **kwargs)

        async def refresh_macro_datasets(self, **kwargs: Any) -> dict[str, Any]:
            macro_calls.append(kwargs)
            return {"updated_tables": 3, "rows_upserted": 42, "errors": {}}

    fake_sync = _ExpiredTushareSync({})
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=fake_sync,  # type: ignore[arg-type]
        sleep_fn=_noop_sleep,
    )

    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.MIN_1, Period.DAY),
            source=DataSource.LONGBRIDGE,
            max_retries=15,
            trigger_source="launchd",
            alert_on_failure=False,
            sync_macro=True,
        )
    )

    # Longbridge synced 600519.SH + 700.HK (4 tasks); Tushare tried ONLY 1 symbol, 0 retries, skipped remaining 3
    assert res["status"] == "partial_failed"
    assert res["succeeded_items"] == 4
    assert res["total_items"] == 8
    assert res["failed_count"] == 1
    assert res["retries_total"] == 0
    assert len(tushare_calls) == 1
    assert "跳过其余 3" in res["summary"]

    # Only 1 ops_sync error row logged in cairn_ops.sqlite (not 4 or 24!)
    errs = ops_db.list_api_errors(source="ops_sync")
    assert len(errs) == 1
    assert errs[0]["error_type"] == "TushareAuthError"
    assert errs[0]["context"]["attempts"] == 1
    assert errs[0]["context"]["retries_used"] == 0
    assert errs[0]["context"]["non_retryable"] is True
    assert errs[0]["context"]["aborted_remaining"] == 3

    # Stage 4 macro refresh still ran with include_tushare=False (free public refreshers unblocked!)
    assert len(macro_calls) == 1
    assert macro_calls[0]["include_free"] is True
    assert macro_calls[0]["include_tushare"] is False

    # 3) Explicit source=TUSHARE in Stage 2 also aborts immediately after 1st auth error
    tushare_calls.clear()
    res_ts = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.DAY,),
            source=DataSource.TUSHARE,
            max_retries=15,
            trigger_source="cli",
            alert_on_failure=False,
            sync_macro=False,
        )
    )
    assert res_ts["status"] == "failed"
    assert res_ts["failed_count"] == 1
    assert res_ts["retries_total"] == 0
    assert len(tushare_calls) == 1


def test_ops_daily_sync_tail_recovery_heals_early_connect_outage_and_static_info(tmp_path: Path) -> None:
    """Reproduces Run #99: early Connect outage exhausts static_info & 1st item, then clears mid-run."""
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    fake_lark = _FakeLarkNotifier(should_succeed=True)

    # Simulate an outage lasting through static_info (6 calls), 600519.SH 1m (6 calls with max_retries=5),
    # and the first 2 attempts of 600519.SH day -> recovers on 600519.SH day attempt 3!
    state = {"static_calls": 0, "network_up": False}

    class _OutageThenRecoverSync(_FakeDataSyncService):
        async def get_longbridge_syncer(self, *, allow_interactive_oauth: bool = False):
            class _LB:
                async def sync_static_info(self, symbols: list[str]):
                    state["static_calls"] += 1
                    if not state["network_up"]:
                        raise RuntimeError(
                            "OpenApiException: error sending request for url "
                            "(https://openapi.longbridge.com/quote/static-info): client error (Connect)"
                        )
                    return []

            return _LB()

    def _cn_1m(attempt: int, _source: DataSource) -> SyncReport:
        if not state["network_up"]:
            raise RuntimeError(
                "OpenApiException: error sending request for url "
                "(https://openapi.longbridge.com/quote/history-candlesticks): client error (Connect)"
            )
        return SyncReport(
            symbol="600519.SH",
            period=Period.MIN_1,
            session=TradeSessionFilter.INTRADAY,
            fetched_bars=241,
            total_cached_bars=241,
            api_calls=1,
            cache_hit_only=False,
            new_quota_consumed=False,
            source="longbridge",
        )

    def _cn_day(attempt: int, _source: DataSource) -> SyncReport:
        if attempt < 3:
            raise RuntimeError(
                "OpenApiException: error sending request for url "
                "(https://openapi.longbridge.com/quote/history-candlesticks): client error (Connect)"
            )
        state["network_up"] = True
        return SyncReport(
            symbol="600519.SH",
            period=Period.DAY,
            session=TradeSessionFilter.INTRADAY,
            fetched_bars=15,
            total_cached_bars=500,
            api_calls=1,
            cache_hit_only=False,
            new_quota_consumed=False,
            source="longbridge",
        )

    fake_sync = _OutageThenRecoverSync(
        {
            ("600519.SH", "1m"): _cn_1m,
            ("600519.SH", "day"): _cn_day,
        }
    )
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=fake_sync,  # type: ignore[arg-type]
        lark_notifier=fake_lark,  # type: ignore[arg-type]
        sleep_fn=_noop_sleep,
    )

    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.MIN_1, Period.DAY),
            source=DataSource.LONGBRIDGE,
            max_retries=5,
            trigger_source="launchd",
            alert_on_failure=True,
        )
    )

    assert res["status"] == "ok"
    assert res["ok"] is True
    assert res["total_items"] == 4
    assert res["succeeded_items"] == 4
    assert res["failed_count"] == 0
    assert res["tail_recovered"] == 1
    assert res["static_info_tail_recovered"] is True
    assert res["alert_sent"] is False
    assert fake_lark.sent_cards == []
    # static_info: 6 failed main attempts + 1 successful tail attempt = 7
    assert state["static_calls"] == 7
    # 600519.SH 1m: 6 failed main attempts + 1 successful tail attempt = 7
    assert fake_sync.calls[("600519.SH", "1m")] == 7
    # No residual error rows written to cairn_ops.sqlite since both healed in-run
    assert ops_db.list_api_errors(source="ops_sync") == []
    assert "尾轮恢复 1 项" in res["summary"]


def test_ops_daily_sync_skips_tail_recovery_when_all_items_fail(tmp_path: Path) -> None:
    """When connectivity never recovers (0 subsequent successes), skip tail pass to avoid wasted retries."""
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    connect_err = RuntimeError("client error (Connect)")
    fake_sync = _FakeDataSyncService(
        {
            ("600519.SH", "1m"): connect_err,
            ("600519.SH", "day"): connect_err,
            ("700.HK", "1m"): connect_err,
            ("700.HK", "day"): connect_err,
        }
    )
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=fake_sync,  # type: ignore[arg-type]
        sleep_fn=_noop_sleep,
    )

    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets={Market.CN, Market.HK},
            periods=(Period.MIN_1, Period.DAY),
            source=DataSource.LONGBRIDGE,
            max_retries=2,
            trigger_source="launchd",
            alert_on_failure=False,
        )
    )

    assert res["status"] == "failed"
    assert res["succeeded_items"] == 0
    assert res["failed_count"] == 4
    assert res["tail_recovered"] == 0
    # Each item tried exactly 1 + 2 = 3 times (NO extra tail pass!)
    assert all(v == 3 for v in fake_sync.calls.values())
    errs = ops_db.list_api_errors(source="ops_sync")
    assert len(errs) == 4
    assert all(e["context"]["tail_recovery_attempted"] is False for e in errs)


def test_ops_gap_repair_tail_recovery_heals_early_outage_cluster(tmp_path: Path) -> None:
    """If an early gap cluster exhausts retries during a transient outage and later clusters succeed, tail pass heals it."""
    settings, state_db, store, ops_db, auth_svc = _make_ops_env(tmp_path)
    day1 = (datetime.now(timezone.utc) - timedelta(days=3)).astimezone(MARKET_TIMEZONES[Market.CN]).date()
    day2 = (datetime.now(timezone.utc) - timedelta(days=2)).astimezone(MARKET_TIMEZONES[Market.CN]).date()
    store.save_bars(_make_cn_day_bars("600519.SH", day1.year, day1.month, day1.day, skip_hm={(10, 15)}), session=TradeSessionFilter.INTRADAY)
    store.save_bars(_make_cn_day_bars("600519.SH", day2.year, day2.month, day2.day, skip_hm={(10, 16)}), session=TradeSessionFilter.INTRADAY)

    state = {"network_up": False, "calls": {day1.isoformat(): 0, day2.isoformat(): 0}}

    class _FlakyGapDataSync(DataSyncService):
        async def repair_symbol_day_gaps(
            self,
            *,
            symbol: str,
            gaps,
            allow_interactive_oauth: bool = False,
        ) -> dict[str, Any]:
            td = gaps[0].trade_date
            state["calls"][td] = state["calls"].get(td, 0) + 1
            if td == day1.isoformat() and not state["network_up"]:
                raise RuntimeError("client error (Connect)")
            if td == day2.isoformat():
                state["network_up"] = True
            return {
                "symbol": symbol,
                "trade_date": td,
                "api_calls": 1,
                "bars_added": 1,
                "repaired_gaps": len(gaps),
                "verified_empty_gaps": 0,
            }

    data_sync_svc = _FlakyGapDataSync(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        universe_path=settings.universe_file,
    )
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        data_sync_service=data_sync_svc,
        sleep_fn=_noop_sleep,
    )

    res = asyncio.run(
        ops_svc.run_gap_repair(
            symbols=["600519.SH"],
            lookback_days=7,
            max_retries=2,
            trigger_source="launchd",
            alert_on_failure=False,
        )
    )

    assert res["status"] == "ok"
    assert res["ok"] is True
    assert res["clusters_total"] == 2
    assert res["clusters_succeeded"] == 2
    assert res["tail_recovered"] == 1
    assert res["failed_count"] == 0
    assert state["calls"][day1.isoformat()] == 4  # 3 failed main attempts + 1 successful tail attempt
    assert state["calls"][day2.isoformat()] == 1
    assert ops_db.list_api_errors(source="ops_gap_repair") == []


def test_ops_precheck_treats_isolated_connect_error_as_transient(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    ops_db = OpsLogDatabase(tmp_path / "data" / "cairn_ops.sqlite")

    class _HealthyMgr:
        def get_launchd_status(self):
            return {"loaded": True, "pid": 1234}

        def status(self, *, clean_stale: bool = False):
            return type("St", (), {"running": True, "state": None})()

    monkeypatch.setattr("cairn.cli.main._build_daemon_manager", lambda settings=None: (settings, _HealthyMgr()))
    monkeypatch.setattr(
        "cairn.cli.main.probe_local_cairn_web",
        lambda host="127.0.0.1", port=8787: {"url": "http://127.0.0.1:8787"},
    )

    runner = CliRunner()
    # 1) Single isolated client error (Connect) without a failed job -> exit 1 (skip)
    ops_db.record_api_error(
        source="ops_sync",
        endpoint="longbridge:static_info",
        error_type="OpenApiException",
        message="OpenApiException: error sending request for url (https://openapi.longbridge.com/quote/static-info): client error (Connect)",
    )
    res_skip = runner.invoke(cli_app, ["ops", "precheck", "--hours", "24", "--min-repeat", "3"])
    assert res_skip.exit_code == 1, res_skip.output

    # 2) Repeated 3 times -> exit 0 (trigger)
    for _ in range(2):
        ops_db.record_api_error(
            source="ops_sync",
            endpoint="longbridge:static_info",
            error_type="OpenApiException",
            message="OpenApiException: error sending request for url (https://openapi.longbridge.com/quote/static-info): client error (Connect)",
        )
    res_trigger = runner.invoke(cli_app, ["ops", "precheck", "--hours", "24", "--min-repeat", "3"])
    assert res_trigger.exit_code == 0, res_trigger.output
    assert "ANOMALY_DETECTED" in res_trigger.output





