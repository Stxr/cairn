"""Offline unit tests for unified DataSyncService routing, TushareSyncer, CLI, and Web API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import SyncReport
from cairn.data.tushare import MacroDataStore, TushareHttpClient, TushareSyncer
from cairn.service.auth_service import AuthService
from cairn.service.data_sync_service import DataSource, DataSyncService, resolve_symbol_source
from cairn.web.app import create_app


class _FakeTushareClient(TushareHttpClient):
    """Deterministic offline stub for TushareHttpClient."""

    def __init__(self) -> None:
        super().__init__(token="fake_ts_token", min_interval_seconds=0.0, max_retries=1)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def query(
        self,
        api_name: str,
        params: dict[str, Any] | None = None,
        fields: str = "",
    ) -> list[dict[str, Any]]:
        self.total_requests += 1
        p = dict(params or {})
        self.calls.append((api_name, p))
        if api_name in ("daily", "fund_daily", "index_daily"):
            return [
                {
                    "ts_code": p.get("ts_code", "600519.SH"),
                    "trade_date": "20261126",
                    "open": 1460.0,
                    "high": 1475.0,
                    "low": 1455.0,
                    "close": 1470.0,
                    "vol": 30000.0,
                    "amount": 4400000.0,
                },
                {
                    "ts_code": p.get("ts_code", "600519.SH"),
                    "trade_date": "20261127",
                    "open": 1470.0,
                    "high": 1480.0,
                    "low": 1462.0,
                    "close": 1472.36,
                    "vol": 39808.0,
                    "amount": 5849112.0,
                },
            ]
        if api_name == "adj_factor":
            return [
                {"ts_code": p.get("ts_code", "600519.SH"), "trade_date": "20261126", "adj_factor": 10.0},
                {"ts_code": p.get("ts_code", "600519.SH"), "trade_date": "20261127", "adj_factor": 10.2},
            ]
        if api_name == "us_daily":
            return [
                {
                    "ts_code": p.get("ts_code", "AAPL"),
                    "trade_date": "20261127",
                    "open": 220.0,
                    "high": 225.0,
                    "low": 219.0,
                    "close": 224.5,
                    "vol": 1000000.0,
                    "amount": 224000000.0,
                }
            ]
        if api_name == "stk_mins":
            return [
                {
                    "trade_time": "2026-11-27 09:30:00",
                    "open": 1469.99,
                    "high": 1469.99,
                    "low": 1469.99,
                    "close": 1469.99,
                    "vol": 49100,
                    "amount": 72176509.0,
                },
                {
                    "trade_time": "2026-11-27 09:31:00",
                    "open": 1467.52,
                    "high": 1468.00,
                    "low": 1461.00,
                    "close": 1462.48,
                    "vol": 58300,
                    "amount": 85315254.0,
                },
                {
                    "trade_time": "2026-11-27 11:30:00",
                    "open": 1465.00,
                    "high": 1466.00,
                    "low": 1464.00,
                    "close": 1465.50,
                    "vol": 10000,
                    "amount": 14655000.0,
                },
            ]
        return []


def test_resolve_symbol_source_routing_policy() -> None:
    now = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)

    # Explicit overrides always win
    assert resolve_symbol_source("600519.SH", Period.MIN_1, source=DataSource.TUSHARE, tushare_configured=False) == DataSource.TUSHARE
    assert resolve_symbol_source("600519.SH", Period.DAY, source=DataSource.LONGBRIDGE, tushare_configured=True) == DataSource.LONGBRIDGE

    # Unconfigured Tushare -> always Longbridge
    assert resolve_symbol_source("600519.SH", Period.DAY, source=DataSource.AUTO, tushare_configured=False) == DataSource.LONGBRIDGE

    # Configured Tushare:
    # 1) Daily bars -> Tushare (zero Longbridge quota!)
    assert resolve_symbol_source("600519.SH", Period.DAY, source=DataSource.AUTO, tushare_configured=True) == DataSource.TUSHARE
    assert resolve_symbol_source("AAPL.US", Period.DAY, source=DataSource.AUTO, tushare_configured=True) == DataSource.TUSHARE
    assert resolve_symbol_source("700.HK", Period.DAY, source=DataSource.AUTO, tushare_configured=True) == DataSource.TUSHARE
    # Unmapped index -> falls back to Longbridge
    assert resolve_symbol_source(".SPX.US", Period.DAY, source=DataSource.AUTO, tushare_configured=True) == DataSource.LONGBRIDGE

    # 2) Intraday: HK/US & recent CN 1m -> Longbridge; deep >3.1y CN 1m -> Tushare
    assert resolve_symbol_source("AAPL.US", Period.MIN_1, source=DataSource.AUTO, tushare_configured=True, start_dt=now - timedelta(days=2000), now_utc=now) == DataSource.LONGBRIDGE
    assert resolve_symbol_source("600519.SH", Period.MIN_1, source=DataSource.AUTO, tushare_configured=True, start_dt=now - timedelta(days=30), now_utc=now) == DataSource.LONGBRIDGE
    assert resolve_symbol_source("600519.SH", Period.MIN_1, source=DataSource.AUTO, tushare_configured=True, start_dt=now - timedelta(days=2500), now_utc=now) == DataSource.TUSHARE
    assert resolve_symbol_source("000300.SH", Period.MIN_1, source=DataSource.AUTO, tushare_configured=True, start_dt=now - timedelta(days=2500), now_utc=now) == DataSource.LONGBRIDGE


async def test_data_sync_service_tushare_day_1m_and_cache_hit_skip(tmp_path: Path) -> None:
    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        TUSHARE_TOKEN="fake_ts_token",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)
    fake_ts = _FakeTushareClient()

    svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        tushare_client_factory=lambda: fake_ts,
    )

    # 1) AUTO mode routes daily bars to Tushare without touching Longbridge quota
    rep_day = await svc.sync_symbol(
        symbol="600519.SH",
        period=Period.DAY,
        start_dt=datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2026, 11, 27, 23, 59, tzinfo=timezone.utc),
        source=DataSource.AUTO,
    )
    assert rep_day.source == "tushare"
    assert rep_day.fetched_bars == 2
    assert rep_day.new_quota_consumed is False
    assert len(db.get_month_symbols()) == 0
    assert len(db.get_corp_actions("600519.SH")) == 1

    # 2) Repeat query for same range hits local cache with 0 API calls
    rep_hit = await svc.sync_symbol(
        symbol="600519.SH",
        period=Period.DAY,
        start_dt=datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),  # Saturday within 3d tolerance
        source=DataSource.AUTO,
    )
    assert rep_hit.cache_hit_only is True
    assert rep_hit.api_calls == 0
    assert rep_hit.source == "tushare"

    # 3) Explicit Tushare 1m aligns timestamps to left endpoint (09:30 + 09:31 merged -> 09:30, 11:30 -> 11:29)
    rep_1m = await svc.sync_symbol(
        symbol="600519.SH",
        period=Period.MIN_1,
        start_dt=datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc),
        end_dt=datetime(2026, 11, 27, 23, 59, tzinfo=timezone.utc),
        source=DataSource.TUSHARE,
    )
    assert rep_1m.source == "tushare"
    assert rep_1m.fetched_bars == 2
    assert rep_1m.total_cached_bars == 2

    # 4) Unified status reflects both Longbridge & Tushare cleanly without leaking token
    st = svc.get_status()
    assert st["tushare"]["configured"] is True
    assert "fake_ts_token" not in str(st)
    assert st["longbridge"]["cached_series_count"] == 2


def test_web_api_unified_sync_status_and_source_routing(tmp_path: Path) -> None:
    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        TUSHARE_TOKEN="fake_ts_token_never_leak",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    uni_path = tmp_path / "universe.yaml"
    strat_path = tmp_path / "strategies.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path.write_text("strategies: []\n", encoding="utf-8")
    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)
    fake_ts = _FakeTushareClient()
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
        tushare_client_factory=lambda: fake_ts,
    )

    app = create_app(
        settings=cfg,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
        auth_service=auth_svc,
        data_sync_service=sync_svc,
        dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)

    r_sync = client.post(
        "/api/sync",
        json={
            "symbols": ["AAPL.US"],
            "period": "day",
            "start": "2026-11-26",
            "end": "2026-11-27",
            "source": "auto",
        },
    )
    assert r_sync.status_code == 200, r_sync.text
    body = r_sync.json()
    assert body["synced_count"] == 1
    assert body["reports"][0]["source"] == "tushare"
    assert body["reports"][0]["fetched_bars"] == 1

    r_st = client.get("/api/sync/status")
    assert r_st.status_code == 200, r_st.text
    assert "fake_ts_token_never_leak" not in r_st.text
    st = r_st.json()
    assert st["tushare"]["configured"] is True
    assert st["tushare"]["enabled"] is True
    assert st["tushare"]["token_configured"] is True
    assert "longbridge" in st
    assert "catalog" in st
    assert "backup" in st

    # Toggle Tushare OFF via Web API -> persisted to .env and hot-reloaded immediately
    r_off = client.post("/api/sync/tushare-config", json={"enabled": False})
    assert r_off.status_code == 200, r_off.text
    off_body = r_off.json()
    assert off_body["tushare"]["enabled"] is False
    assert off_body["tushare"]["configured"] is False
    assert off_body["tushare"]["token_configured"] is True
    assert off_body["auth"]["tushare_enabled"] is False
    assert "TUSHARE_ENABLED=false" in cfg.env_file_path.read_text(encoding="utf-8")

    # Toggle Tushare back ON
    r_on = client.post("/api/sync/tushare-config", json={"enabled": True})
    assert r_on.status_code == 200, r_on.text
    assert r_on.json()["tushare"]["configured"] is True
    assert r_on.json()["auth"]["tushare_enabled"] is True


async def test_tushare_disabled_routes_auto_sync_to_longbridge(tmp_path: Path) -> None:
    """When TUSHARE_ENABLED=false even with a token present, AUTO sync skips Tushare and uses Longbridge."""
    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_LOGS_DIR=tmp_path / "logs",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        TUSHARE_TOKEN="expiring_token",
        TUSHARE_ENABLED=False,
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)

    fake_ts = _FakeTushareClient()

    class _StubLongbridgeSyncer:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.corp_calls: list[str] = []

        async def sync_static_info(self, symbols: list[str]) -> list[Any]:
            return []

        async def sync_symbol(
            self,
            *,
            symbol: str,
            period: Period,
            start_dt: datetime,
            end_dt: datetime | None = None,
            session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
            force_refresh: bool = False,
        ) -> SyncReport:
            self.calls.append(symbol)
            return SyncReport(
                symbol=symbol,
                period=period,
                session=session,
                fetched_bars=2,
                total_cached_bars=2,
                api_calls=1,
                cache_hit_only=False,
                new_quota_consumed=True,
                source="longbridge",
            )

        async def sync_corp_actions(
            self,
            symbol: str,
            *,
            session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        ) -> int:
            self.corp_calls.append(symbol)
            return 1

    lb_syncer = _StubLongbridgeSyncer()

    async def _lb_factory() -> _StubLongbridgeSyncer:
        return lb_syncer

    svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=tmp_path / "universe.yaml",
        syncer_factory=_lb_factory,  # type: ignore[arg-type]
        tushare_client_factory=lambda: fake_ts,
    )
    assert svc.has_tushare_token is True
    assert svc.is_tushare_enabled is False
    assert svc.is_tushare_configured is False

    rep = await svc.sync_symbol(
        symbol="600519.SH",
        period=Period.DAY,
        start_dt=datetime(2026, 11, 26, tzinfo=timezone.utc),
        end_dt=datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc),
        source=DataSource.AUTO,
    )
    assert rep.source == "longbridge"
    assert lb_syncer.calls == ["600519.SH"]
    assert lb_syncer.corp_calls == ["600519.SH"]
    assert len(fake_ts.calls) == 0

