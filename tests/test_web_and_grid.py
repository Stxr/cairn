"""Offline unit tests for parameter grid sweep, round-trips, indicators, and FastAPI Web API."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.grid import run_parameter_grid
from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period, SecurityStatic, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.strategy import create_strategy
from cairn.web.app import create_app


def _make_oscillating_bars(symbol: str = "700.HK", count: int = 180) -> list[Bar]:
    market = Market.from_symbol(symbol)
    start = datetime(2026, 3, 2, 1, 30, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for i in range(count):
        ts = start + timedelta(minutes=i)
        # Smooth wave to reliably trigger EMA crossovers and RSI swings
        base = 400.0 + 12.0 * math.sin(i / 8.0) + 0.06 * i
        open_p = base - 0.3
        close_p = base + 0.3 * math.cos(i / 5.0)
        high_p = max(open_p, close_p) + 0.8
        low_p = min(open_p, close_p) - 0.8
        bars.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.MIN_1,
                timestamp=ts,
                open=round(open_p, 3),
                high=round(high_p, 3),
                low=round(low_p, 3),
                close=round(close_p, 3),
                volume=10_000 + (i % 7) * 2_000,
                raw_volume=10_000 + (i % 7) * 2_000,
                turnover=base * 10_000,
            )
        )
    return bars


def test_backtest_records_indicators_and_round_trips() -> None:
    bars = _make_oscillating_bars("AAPL.US", count=180)
    strategy = create_strategy("ema_cross", name="ema_cross", params={"fast_period": 5, "slow_period": 15})
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=2.0)

    res = engine.run("AAPL.US", Period.MIN_1, bars, strategy, record_indicators=True)

    assert res.bars_count == 180
    assert res.closed_round_trips >= 1
    assert len(res.round_trips) == res.closed_round_trips
    assert "ema_5" in res.indicator_series
    assert "ema_15" in res.indicator_series
    assert res.indicator_panes["ema_5"] == "main"
    assert res.indicator_panes["vol_ratio"] == "sub"
    assert len(res.daily_returns) >= 1
    first_rt = res.round_trips[0]
    assert first_rt.exit_ts >= first_rt.entry_ts
    assert first_rt.quantity > 0


def test_parameter_grid_skips_invalid_pairs_and_ranks() -> None:
    bars = _make_oscillating_bars("AAPL.US", count=160)
    grid = run_parameter_grid(
        symbol="AAPL.US",
        period=Period.MIN_1,
        bars=bars,
        strategy_type="ema_cross",
        x_param="fast_period",
        x_values=[5, 10, 15],
        y_param="slow_period",
        y_values=[10, 15, 25],
        metric="total_return_pct",
    )

    # Valid pairs where fast < slow: (5,10),(5,15),(5,25),(10,15),(10,25),(15,25) => 6 evaluated, 3 skipped
    assert grid.total_combinations == 9
    assert grid.evaluated_combinations == 6
    assert grid.skipped_combinations == 3
    assert grid.best is not None
    assert grid.cells[0] == grid.best
    # Verify descending order by total_return_pct
    returns = [c.total_return_pct for c in grid.cells]
    assert returns == sorted(returns, reverse=True)


def test_web_api_full_offline_workflow(tmp_path: Path) -> None:
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        CAIRN_FEISHU_APP_SECRET="super_secret_should_never_leak",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)

    # Seed synthetic cached bars for HK and CN
    hk_bars = _make_oscillating_bars("700.HK", count=160)
    cn_bars = _make_oscillating_bars("600519.SH", count=160)
    store.save_bars(hk_bars)
    store.save_bars(cn_bars)
    state_db.upsert_static(
        SecurityStatic(symbol="700.HK", market=Market.HK, name_zh="腾讯控股", currency="HKD", lot_size=100)
    )
    state_db.record_symbol_query("700.HK", budget=380)
    state_db.log_signal(
        Signal(
            signal_id="sig-test-1",
            strategy="ema_cross_fast",
            symbol="700.HK",
            market=Market.HK,
            period=Period.MIN_1,
            side=SignalSide.BUY,
            price=405.2,
            timestamp=hk_bars[-1].timestamp,
            reason="测试信号",
            indicators={"ema_9": 405.1},
        )
    )

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    # 1. Health & Overview (and verify secret never leaked)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["cn_hard_locked"] is True

    r_ov = client.get("/api/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["cached_symbols_count"] == 2
    assert ov["total_bars"] == 320
    assert ov["quota"]["used"] == 1
    assert ov["signals_total"] == 1

    # 2. Cache & Quota & Bars & Strategies
    r_cache = client.get("/api/cache")
    assert r_cache.status_code == 200
    assert len(r_cache.json()["items"]) == 2

    r_quota = client.get("/api/quota")
    assert r_quota.status_code == 200
    assert r_quota.json()["used"] == 1

    r_bars = client.get("/api/bars", params={"symbol": "700.HK", "period": "1m"})
    assert r_bars.status_code == 200
    assert r_bars.json()["count"] == 160

    r_strats = client.get("/api/strategies")
    assert r_strats.status_code == 200
    assert len(r_strats.json()["builtins"]) >= 3

    # 3. Single Backtest Run
    r_bt = client.post(
        "/api/backtest/run",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
            "capital": 200000,
            "slippage_bps": 2,
        },
    )
    assert r_bt.status_code == 200
    bt_data = r_bt.json()
    assert bt_data["summary"]["symbol"] == "700.HK"
    assert len(bt_data["bars"]) == 160
    assert "ema_5" in bt_data["indicators"]
    assert len(bt_data["equity_curve"]) == 160

    # 4. Batch Multi-Symbol Backtest
    r_batch = client.post(
        "/api/backtest/batch",
        json={
            "symbols": ["700.HK", "600519.SH", "UNKNOWN.US"],
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
        },
    )
    assert r_batch.status_code == 200
    batch_data = r_batch.json()
    assert len(batch_data["results"]) == 2
    assert "UNKNOWN.US" in batch_data["missing_symbols"]

    # 5. Parameter Grid Search
    r_grid = client.post(
        "/api/backtest/grid",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ema_cross",
            "x_param": "fast_period",
            "x_values": [5, 8],
            "y_param": "slow_period",
            "y_values": [12, 20],
            "metric": "sharpe_ratio",
        },
    )
    assert r_grid.status_code == 200
    grid_data = r_grid.json()
    assert grid_data["evaluated_combinations"] == 4
    assert grid_data["best"] is not None

    # 6. Monitor Snapshot (verify no secret leakage)
    r_mon = client.get("/api/monitor/snapshot")
    assert r_mon.status_code == 200
    assert "super_secret_should_never_leak" not in r_mon.text
    mon_data = r_mon.json()
    assert mon_data["cn_hard_locked"] is True
    assert len(mon_data["signals"]) == 1
    assert mon_data["signals"][0]["signal_id"] == "sig-test-1"


def test_web_api_auto_sync_on_cache_miss_and_manual_sync(tmp_path: Path) -> None:
    from cairn.data.syncer import SyncReport

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)

    sync_calls: list[str] = []

    class _FakeSyncer:
        async def sync_static_info(self, symbols: list[str]) -> list[SecurityStatic]:
            return []

        async def sync_corp_actions(self, symbol: str) -> int:
            return 0

        async def sync_symbol(
            self,
            symbol: str,
            period: Period,
            start_dt: datetime,
            end_dt: datetime | None = None,
            session=None,
            force_refresh: bool = False,
        ) -> SyncReport:
            sync_calls.append(symbol.upper())
            bars = _make_oscillating_bars(symbol.upper(), count=120)
            total = store.save_bars(bars)
            return SyncReport(
                symbol=symbol.upper(),
                period=period,
                session=session,
                fetched_bars=len(bars),
                total_cached_bars=total,
                api_calls=1,
                cache_hit_only=False,
                new_quota_consumed=True,
                note="模拟自动同步完成",
            )

    async def _factory():
        return _FakeSyncer()  # type: ignore[return-value]

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
        syncer_factory=_factory,
    )
    client = TestClient(app)

    # First call: cold cache -> auto_sync triggers automatically and completes backtest
    r1 = client.post(
        "/api/backtest/run",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
            "auto_sync": True,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["sync_info"]["synced"] is True
    assert d1["sync_info"]["fetched_bars"] == 120
    assert len(d1["bars"]) == 120
    assert sync_calls == ["700.HK"]

    # Second call: warm local cache -> 0 sync calls!
    r2 = client.post(
        "/api/backtest/run",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
            "auto_sync": True,
        },
    )
    assert r2.status_code == 200
    assert "sync_info" not in r2.json()
    assert sync_calls == ["700.HK"]

    # Manual /api/sync endpoint
    r_sync = client.post(
        "/api/sync",
        json={"symbols": ["AAPL.US"], "period": "1m", "days": 7},
    )
    assert r_sync.status_code == 200
    assert r_sync.json()["total_fetched_bars"] == 120
    assert sync_calls == ["700.HK", "AAPL.US"]


def test_symbol_catalog_normalization_and_search_api(tmp_path: Path) -> None:
    from cairn.data.catalog import (
        _map_suggest_row,
        _parse_nasdaq_pipe_file,
        normalize_cn_symbol,
        normalize_hk_code,
        normalize_us_symbol,
    )

    assert normalize_hk_code("00700") == "700"
    assert normalize_hk_code("09988") == "9988"
    assert normalize_cn_symbol("601138", 1) == ("601138.SH", "601138")
    assert normalize_cn_symbol("300308", 0) == ("300308.SZ", "300308")
    assert normalize_us_symbol("BRK/B") == ("BRK.B.US", "BRK.B")

    nasdaq_sample = (
        "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
        "AMD|Advanced Micro Devices, Inc. - Common Stock|Q|N|N|100|N|N\n"
        "QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N\n"
        "ZVZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N\n"
        "File Creation Time: 1127202612:00|||||||\n"
    )
    parsed = _parse_nasdaq_pipe_file(nasdaq_sample, is_nasdaq=True)
    assert [p["symbol"] for p in parsed] == ["AMD.US", "QQQ.US"]
    assert parsed[0]["name_en"] == "Advanced Micro Devices, Inc."
    assert parsed[1]["asset_type"] == "ETF"

    mapped_cn = _map_suggest_row(
        {"Code": "601138", "Name": "工业富联", "MktNum": "1", "Classify": "AStock", "PinYin": "GYFL"}
    )
    assert mapped_cn is not None and mapped_cn["symbol"] == "601138.SH" and mapped_cn["pinyin"] == "GYFL"
    assert _map_suggest_row({"Code": "831969", "Name": "埃蒙迪", "MktNum": "0", "Classify": "NEEQ"}) is None

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    state_db.upsert_catalog_entries(
        [
            {
                "symbol": "601138.SH",
                "code": "601138",
                "market": "CN",
                "name_zh": "工业富联",
                "pinyin": "GYFL",
                "asset_type": "STOCK",
                "source": "eastmoney",
            },
            {
                "symbol": "300308.SZ",
                "code": "300308",
                "market": "CN",
                "name_zh": "中际旭创",
                "pinyin": "ZJXC",
                "asset_type": "STOCK",
                "source": "eastmoney",
            },
            {
                "symbol": "AMD.US",
                "code": "AMD",
                "market": "US",
                "name_zh": "超威半导体",
                "name_en": "Advanced Micro Devices, Inc.",
                "pinyin": "CWBDT",
                "asset_type": "STOCK",
                "source": "nasdaqtrader",
            },
        ]
    )

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r_status = client.get("/api/catalog/status")
    assert r_status.status_code == 200
    assert r_status.json()["total"] == 3

    # Search by Chinese name, ticker, and pinyin offline (allow_online=false)
    r_cn = client.get("/api/symbols/search", params={"q": "工业富联", "allow_online": "false"})
    assert r_cn.status_code == 200
    assert r_cn.json()["items"][0]["symbol"] == "601138.SH"

    r_cn2 = client.get("/api/symbols/search", params={"q": "中际旭创", "allow_online": "false"})
    assert r_cn2.status_code == 200
    assert r_cn2.json()["items"][0]["symbol"] == "300308.SZ"

    r_us = client.get("/api/symbols/search", params={"q": "AMD", "allow_online": "false"})
    assert r_us.status_code == 200
    assert r_us.json()["items"][0]["symbol"] == "AMD.US"
    assert r_us.json()["items"][0]["name"] == "超威半导体"
