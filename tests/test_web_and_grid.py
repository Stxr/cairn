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

    # Third call: explicit refresh_latest=True triggers incremental tail sync even with warm cache
    r3 = client.post(
        "/api/backtest/run",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
            "auto_sync": True,
            "refresh_latest": True,
        },
    )
    assert r3.status_code == 200
    assert r3.json()["sync_info"]["synced"] is True
    assert sync_calls == ["700.HK", "700.HK"]

    # GET /api/bars with refresh_latest=true also triggers incremental tail sync
    r_bars = client.get("/api/bars", params={"symbol": "700.HK", "period": "1m", "refresh_latest": "true"})
    assert r_bars.status_code == 200
    assert r_bars.json()["sync_info"]["synced"] is True
    assert sync_calls == ["700.HK", "700.HK", "700.HK"]

    # Manual /api/sync endpoint
    r_sync = client.post(
        "/api/sync",
        json={"symbols": ["AAPL.US"], "period": "1m", "days": 7},
    )
    assert r_sync.status_code == 200
    assert r_sync.json()["total_fetched_bars"] == 120
    assert sync_calls == ["700.HK", "700.HK", "700.HK", "AAPL.US"]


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


def test_web_api_compare_strategies_and_ranked_batch_symbols(tmp_path: Path) -> None:
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        GEMINI_API_KEY="",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    store.save_bars(_make_oscillating_bars("AAPL.US", count=180))
    store.save_bars(_make_oscillating_bars("700.HK", count=180))

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    # 1. Compare all deterministic strategies for a single symbol
    r_all = client.post(
        "/api/backtest/compare-strategies",
        json={
            "symbol": "AAPL.US",
            "period": "1m",
            "metric": "total_return_pct",
            "auto_sync": False,
        },
    )
    assert r_all.status_code == 200, r_all.text
    d_all = r_all.json()
    assert d_all["symbol"] == "AAPL.US"
    assert d_all["metric"] == "total_return_pct"
    assert len(d_all["results"]) >= 6
    assert d_all["best"] == d_all["results"][0]
    assert d_all["results"][0]["rank"] == 1
    returns = [r["total_return_pct"] for r in d_all["results"]]
    assert returns == sorted(returns, reverse=True)

    # 2. Compare a user-selected subset of strategies, sorted by min max_drawdown_pct ascending,
    #    and verify unconfigured ai_fusion is gracefully skipped rather than failing the request
    r_sub = client.post(
        "/api/backtest/compare-strategies",
        json={
            "symbol": "AAPL.US",
            "period": "1m",
            "strategy_types": ["ema_cross", "vpa_breakout", "rsi_reversion", "ai_fusion"],
            "params_by_strategy": {"ema_cross": {"fast_period": 5, "slow_period": 15}},
            "metric": "max_drawdown_pct",
            "auto_sync": False,
        },
    )
    assert r_sub.status_code == 200, r_sub.text
    d_sub = r_sub.json()
    assert {r["strategy_type"] for r in d_sub["results"]} == {"ema_cross", "vpa_breakout", "rsi_reversion"}
    drawdowns = [r["max_drawdown_pct"] for r in d_sub["results"]]
    assert drawdowns == sorted(drawdowns)
    ema_row = next(r for r in d_sub["results"] if r["strategy_type"] == "ema_cross")
    assert ema_row["params"]["fast_period"] == 5
    assert ema_row["params"]["slow_period"] == 15
    assert any(s["strategy_type"] == "ai_fusion" for s in d_sub["skipped"])

    # 3. Compare selected symbols for a single strategy with deduplication & metric ranking
    r_batch = client.post(
        "/api/backtest/batch",
        json={
            "symbols": ["AAPL.US", "700.HK", "AAPL.US"],
            "period": "1m",
            "strategy_type": "ema_cross",
            "params": {"fast_period": 5, "slow_period": 15},
            "metric": "total_return_pct",
            "auto_sync": False,
        },
    )
    assert r_batch.status_code == 200, r_batch.text
    d_batch = r_batch.json()
    assert d_batch["metric"] == "total_return_pct"
    assert len(d_batch["results"]) == 2
    assert d_batch["best"] == d_batch["results"][0]
    assert d_batch["results"][0]["rank"] == 1
    b_returns = [r["total_return_pct"] for r in d_batch["results"]]
    assert b_returns == sorted(b_returns, reverse=True)


async def test_three_adapter_watchlist_web_cli_feishu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Web API, CLI (`cairn watchlist`), and Feishu (`/watch`) share one `WatchlistService` & `universe.yaml`."""
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app
    from cairn.notify.lark_bot import LarkCommandRouter
    from cairn.service.watchlist_service import WatchlistService

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    uni_path = settings.universe_file
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    state_db.upsert_catalog_entries(
        [
            {
                "symbol": "NVDA.US",
                "code": "NVDA",
                "market": "US",
                "name_zh": "英伟达",
                "name_en": "NVIDIA Corporation",
                "pinyin": "YWD",
                "asset_type": "STOCK",
                "source": "test",
            },
            {
                "symbol": "601138.SH",
                "code": "601138",
                "market": "CN",
                "name_zh": "工业富联",
                "name_en": "Foxconn Industrial Internet",
                "pinyin": "GYFL",
                "asset_type": "STOCK",
                "source": "test",
            },
        ]
    )

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=uni_path,
        strategies_path=settings.strategies_file,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    # 1. Web API add (auto-resolves name from catalog & enforces CN read-only) + delete dot-prefixed index
    r_add_us = client.post("/api/watchlist", json={"symbol": "nvda.us"})
    assert r_add_us.status_code == 200, r_add_us.text
    d_us = r_add_us.json()
    assert d_us["added"] is True
    assert d_us["symbol"] == "NVDA.US"
    assert d_us["name"] == "英伟达"
    assert d_us["market"] == "US"

    r_add_cn = client.post("/api/watchlist", json={"symbol": "601138.sh"})
    assert r_add_cn.status_code == 200, r_add_cn.text
    r_list_cn = client.get("/api/watchlist", params={"market": "CN"})
    assert r_list_cn.status_code == 200
    cn_item = next(x for x in r_list_cn.json()["items"] if x["symbol"] == "601138.SH")
    assert cn_item["name"] == "工业富联"
    assert cn_item["tradeable"] is False
    assert cn_item["cn_hard_locked"] is True

    # Dot-prefixed symbol round-trip
    assert client.post("/api/watchlist", json={"symbol": ".NDX.US", "name": "纳指100"}).status_code == 200
    r_del_dot = client.delete("/api/watchlist/.NDX.US")
    assert r_del_dot.status_code == 200
    assert r_del_dot.json()["removed"] is True
    assert client.delete("/api/watchlist/.NDX.US").status_code == 404

    # 2. CLI `cairn watchlist` reads & mutates the exact same universe.yaml
    runner = CliRunner()
    res_list = runner.invoke(cli_app, ["watchlist", "list", "--market", "US"])
    assert res_list.exit_code == 0, res_list.output
    assert "NVDA.US" in res_list.output

    res_add = runner.invoke(cli_app, ["watchlist", "add", "9988.HK", "--name", "阿里巴巴"])
    assert res_add.exit_code == 0, res_add.output
    assert "9988.HK" in res_add.output

    res_rm = runner.invoke(cli_app, ["watchlist", "rm", "601138.SH"])
    assert res_rm.exit_code == 0, res_rm.output
    assert "601138.SH" in res_rm.output

    # 3. Feishu `/watch` commands read & mutate the exact same universe.yaml
    wl_svc = WatchlistService(universe_path=uni_path, state_db=state_db)
    router = LarkCommandRouter(
        state_db=state_db,
        store=store,
        quota_budget=380,
        watchlist_provider=wl_svc.list_watchlist,
        watchlist_adder=wl_svc.add_symbol,
        watchlist_remover=wl_svc.remove_symbol,
    )
    c_list = await router.handle_text_command("/watch", sender_open_id="ou_owner")
    assert c_list is not None and c_list["schema"] == "2.0"
    assert "9988.HK" in str(c_list)

    c_add = await router.handle_text_command("/watch add AMD.US 超威半导体", sender_open_id="ou_owner")
    assert c_add is not None and "AMD.US" in str(c_add)

    c_rm = await router.handle_text_command("/watch rm NVDA.US", sender_open_id="ou_owner")
    assert c_rm is not None and "已从 US 观察池移除" in str(c_rm)

    # Confirm final state visible from Web API
    final_syms = {x["symbol"] for x in client.get("/api/watchlist").json()["items"]}
    assert "9988.HK" in final_syms
    assert "AMD.US" in final_syms
    assert "NVDA.US" not in final_syms
    assert "601138.SH" not in final_syms

    # 4. Batch add / batch remove via shared WatchlistService -> Web API & CLI
    r_badd = client.post(
        "/api/watchlist/batch",
        json={
            "items": [
                {"symbol": "nvda.us"},
                {"symbol": "601138.sh"},
                {"symbol": "9988.HK"},  # already exists
                {"symbol": "INVALID_CODE"},  # invalid
            ]
        },
    )
    assert r_badd.status_code == 200, r_badd.text
    d_badd = r_badd.json()
    assert d_badd["added_count"] == 2
    assert d_badd["already_exists_count"] == 1
    assert d_badd["invalid_count"] == 1
    cn_after_batch = next(x for x in d_badd["items"] if x["symbol"] == "601138.SH")
    assert cn_after_batch["tradeable"] is False and cn_after_batch["cn_hard_locked"] is True

    r_brm = client.post(
        "/api/watchlist/batch-remove",
        json={"symbols": ["NVDA.US", "601138.SH", "NO_SUCH.US"]},
    )
    assert r_brm.status_code == 200, r_brm.text
    d_brm = r_brm.json()
    assert d_brm["removed_count"] == 2
    assert d_brm["not_found_count"] == 1
    assert d_brm["not_found"] == ["NO_SUCH.US"]

    # CLI batch add, batch remove, and market clear
    res_cli_badd = runner.invoke(cli_app, ["watchlist", "add", "700.HK", "3690.HK", "AAPL.US"])
    assert res_cli_badd.exit_code == 0, res_cli_badd.output
    assert "批量添加" in res_cli_badd.output

    res_cli_brm = runner.invoke(cli_app, ["watchlist", "rm", "700.HK", "AAPL.US"])
    assert res_cli_brm.exit_code == 0, res_cli_brm.output
    assert "批量移除 2 只" in res_cli_brm.output

    res_cli_clear = runner.invoke(cli_app, ["watchlist", "rm", "--market", "HK", "--all", "--yes"])
    assert res_cli_clear.exit_code == 0, res_cli_clear.output
    assert "已清空 HK 观察池" in res_cli_clear.output
    hk_after_clear = client.get("/api/watchlist", params={"market": "HK"}).json()["items"]
    assert hk_after_clear == []


def test_common_technical_indicators_and_bars_api(tmp_path: Path) -> None:
    from cairn.strategy.indicators import SUPPORTED_COMMON_INDICATORS, compute_common_indicators

    bars = _make_oscillating_bars("700.HK", count=140)
    computed = compute_common_indicators(bars, SUPPORTED_COMMON_INDICATORS)

    # Main overlays
    assert "ma_5" in computed and computed["ma_5"]["pane"] == "main"
    assert "ma_60" in computed and len(computed["ma_60"]["points"]) == 140 - 60 + 1
    assert "ema_12" in computed and computed["ema_12"]["pane"] == "main"
    assert "boll_upper" in computed and "boll_mid" in computed and "boll_lower" in computed
    assert "vwap" in computed and len(computed["vwap"]["points"]) == 140

    # Volume MA overlays
    assert "vol_ma5" in computed and computed["vol_ma5"]["pane"] == "volume"
    assert "vol_ma20" in computed and computed["vol_ma20"]["pane"] == "volume"

    # Independent sub-pane oscillators (including MACD histogram)
    assert computed["macd_hist"]["series_type"] == "histogram"
    assert computed["macd_dif"]["group"] == "macd"
    assert computed["macd_dea"]["group"] == "macd"
    assert computed["rsi_14"]["group"] == "rsi"
    assert all(0.0 <= p["value"] <= 100.0 for p in computed["rsi_14"]["points"])
    assert computed["kdj_k"]["group"] == "kdj" and computed["kdj_d"]["group"] == "kdj" and computed["kdj_j"]["group"] == "kdj"
    assert computed["mfi_14"]["group"] == "mfi"
    assert computed["rvol"]["group"] == "rvol"

    # End-to-end GET /api/bars?indicators=ma,macd,vol,rsi
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    store.save_bars(bars)

    empty_uni = tmp_path / "empty_universe.yaml"
    empty_uni.write_text("markets: {}\n", encoding="utf-8")

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=empty_uni,
        strategies_path=settings.strategies_file,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)
    resp = client.get(
        "/api/bars",
        params={"symbol": "700.HK", "period": "1m", "indicators": "ma,macd,vol,rsi"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["count"] == 140
    inds = data["indicators"]
    assert "ma_20" in inds
    assert "macd_hist" in inds and inds["macd_hist"]["series_type"] == "histogram"
    assert "vol_ma5" in inds and inds["vol_ma5"]["pane"] == "volume"
    assert "rsi_14" in inds and inds["rsi_14"]["group"] == "rsi"


def test_symbol_search_segmented_pagination_and_browse(tmp_path: Path) -> None:
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)

    # 2 cached symbols + 25 catalog symbols (including overlap on 700.HK)
    store.save_bars(_make_oscillating_bars("700.HK", count=20))
    store.save_bars(_make_oscillating_bars("AAPL.US", count=20))
    catalog_rows = [
        {"symbol": "700.HK", "code": "700", "market": "HK", "name_zh": "腾讯控股", "name_en": "Tencent", "pinyin": "TXKG", "asset_type": "STOCK", "source": "test"},
    ]
    for i in range(1, 26):
        code = f"{600000 + i}"
        catalog_rows.append(
            {
                "symbol": f"{code}.SH",
                "code": code,
                "market": "CN",
                "name_zh": f"测试股份{i:02d}",
                "name_en": f"TestCorp{i:02d}",
                "pinyin": f"CSGF{i:02d}",
                "asset_type": "STOCK",
                "source": "test",
            }
        )
    state_db.upsert_catalog_entries(catalog_rows)

    empty_uni = tmp_path / "empty_universe.yaml"
    empty_uni.write_text("markets: {}\n", encoding="utf-8")

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=empty_uni,
        strategies_path=settings.strategies_file,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    # Empty query should paginate smoothly from cached symbols -> full local catalog without duplicates
    collected: list[str] = []
    offset = 0
    pages = 0
    while True:
        resp = client.get(
            "/api/symbols/search",
            params={"q": "", "limit": 8, "offset": offset, "allow_online": "false"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        batch = [item["symbol"] for item in data["items"]]
        collected.extend(batch)
        pages += 1
        if not data["has_more"]:
            break
        offset = data["next_offset"]
        assert pages <= 10

    assert pages == 4  # 27 unique symbols (2 cached + 25 non-overlapping catalog) / 8 per page
    assert len(collected) == 27
    assert len(set(collected)) == 27  # zero duplicates across page boundaries
    assert set(collected[:2]) == {"700.HK", "AAPL.US"}  # cached symbols always prioritized first

    # Filtered search pagination (query="测试股份")
    r_p1 = client.get("/api/symbols/search", params={"q": "测试股份", "limit": 10, "offset": 0, "allow_online": "false"})
    r_p2 = client.get("/api/symbols/search", params={"q": "测试股份", "limit": 10, "offset": 10, "allow_online": "false"})
    r_p3 = client.get("/api/symbols/search", params={"q": "测试股份", "limit": 10, "offset": 20, "allow_online": "false"})
    assert r_p1.json()["has_more"] is True and len(r_p1.json()["items"]) == 10
    assert r_p2.json()["has_more"] is True and len(r_p2.json()["items"]) == 10
    assert r_p3.json()["has_more"] is False and len(r_p3.json()["items"]) == 5
    all_filtered = [x["symbol"] for r in (r_p1, r_p2, r_p3) for x in r.json()["items"]]
    assert len(set(all_filtered)) == 25


def test_global_markets_snapshot_timeline_and_kline_api(tmp_path: Path) -> None:
    import httpx
    from cairn.service.global_market_service import GlobalMarketService

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "fearandgreed/graphdata" in url:
            return httpx.Response(
                200,
                json={
                    "fear_and_greed": {
                        "score": 56.4,
                        "rating": "greed",
                        "previous_close": 52.0,
                        "previous_1_week": 48.0,
                    },
                    "fear_and_greed_historical": {
                        "data": [
                            {"x": 1794614400000.0, "y": 44.2, "rating": "fear"},       # 2026-11-14
                            {"x": 1794700800000.0, "y": 48.5, "rating": "neutral"},    # 2026-11-15
                            {"x": 1795737600000.0, "y": 56.4, "rating": "greed"},      # 2026-11-27
                        ]
                    },
                },
            )
        if "api.alternative.me/fng" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"value": "34", "value_classification": "Fear", "timestamp": "1795737600"},
                        {"value": "30", "value_classification": "Fear", "timestamp": "1794700800"},
                    ]
                },
            )
        if "datacenter-web.eastmoney.com" in url:
            rpt = request.url.params.get("reportName", "")
            flt = request.url.params.get("filter", "")
            if rpt == "RPT_ECONOMY_CPI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_SEQUENTIAL": 0.0}]}})
            if rpt == "RPT_ECONOMY_PPI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASE_SAME": 5.7}]}})
            if rpt == "RPT_ECONOMY_CURRENCY_SUPPLY":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASIC_CURRENCY_SAME": 7.1, "CURRENCY_SAME": 4.4}]}})
            if rpt == "RPT_ECONOMY_PMI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "MAKE_INDEX": 49.3, "NMAKE_INDEX": 49.7}]}})
            if "EMG00000746" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": None}, {"REPORT_DATE": "2026-09-01 00:00:00", "VALUE": 2.6}, {"REPORT_DATE": "2026-08-01 00:00:00", "VALUE": 2.4}]}})
            if "EMG00177799" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 5.0}, {"REPORT_DATE": "2026-09-01 00:00:00", "VALUE": 4.8}]}})
            if "EMG00177897" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 0.3}]}})
            if "EMG00342250" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 4.0}]}})
            if "EMG00358536" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 3.75}]}})
            if "EMG00002790" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 55.5}]}})
            if "EMG00002791" in flt:
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 54.5}]}})
            return httpx.Response(
                200,
                json={
                    "result": {
                        "data": [
                            {"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": None},
                            {"REPORT_DATE": "2026-09-01 00:00:00", "VALUE": 3.7},
                            {"REPORT_DATE": "2026-08-01 00:00:00", "VALUE": 3.4},
                        ]
                    }
                },
            )
        if "ulist.np/get" in url:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "diff": [
                            {"f13": 1, "f12": "000001", "f14": "上证指数", "f2": 3606.49, "f3": 3.73, "f4": 129.7, "f15": 3610.72, "f16": 3467.41, "f17": 3482.38, "f18": 3476.79},
                            {"f13": 122, "f12": "XAU", "f14": "黄金/美元", "f2": 3665.02, "f3": 2.75, "f4": 98.1, "f15": 3670.0, "f16": 3560.0, "f17": 3566.92, "f18": 3566.92},
                            {"f13": 122, "f12": "XAG", "f14": "白银/美元", "f2": 43.9, "f3": 5.68, "f4": 2.36, "f15": 44.1, "f16": 41.5, "f17": 41.54, "f18": 41.54},
                            {"f13": 133, "f12": "USDCNH", "f14": "离岸人民币", "f2": 6.6551, "f3": -0.09, "f4": -0.006, "f15": 6.67, "f16": 6.65, "f17": 6.661, "f18": 6.6611},
                            {"f13": 171, "f12": "US10Y", "f14": "美国10年期国债收益率", "f2": 4.25, "f3": 0.5, "f4": 0.02, "f15": 4.28, "f16": 4.22, "f17": 4.23, "f18": 4.23},
                            {"f13": 171, "f12": "CN10Y", "f14": "中国10年期国债收益率", "f2": 1.85, "f3": -0.2, "f4": -0.01, "f15": 1.86, "f16": 1.84, "f17": 1.86, "f18": 1.86},
                        ]
                    }
                },
            )
        if "kline/get" in url:
            secid = request.url.params.get("secid", "")
            klt = request.url.params.get("klt", "101")
            if klt == "101":
                if secid == "122.XAG":
                    klines = [
                        f"2026-11-{day:02d},40.0,42.0,43.0,39.5,1000,42000"
                        for day in range(1, 28)
                    ]
                elif secid == "171.US10Y":
                    klines = [
                        f"2026-11-{day:02d},4.2,4.3,4.35,4.15,100,430"
                        for day in range(1, 28)
                    ]
                elif secid == "171.CN10Y":
                    klines = [
                        f"2026-11-{day:02d},1.8,1.9,1.92,1.78,100,190"
                        for day in range(1, 28)
                    ]
                else:
                    klines = [
                        f"2026-11-{day:02d},{3500 + day},{3510 + day},{3520 + day},{3495 + day},10000,35000000"
                        for day in range(1, 28)
                    ]
            elif klt == "60":
                klines = [
                    f"2026-11-27 {9 + i:02d}:30,{3580 + i},{3585 + i},{3590 + i},{3578 + i},2000,7000000"
                    for i in range(6)
                ]
            else:
                klines = [
                    f"2026-11-26 14:{i:02d},3500,3501,3502,3499,500,1750000"
                    for i in range(10)
                ] + [
                    f"2026-11-27 09:{30 + i:02d},{3590 + i * 0.5},{3591 + i * 0.5},{3592 + i * 0.5},{3589 + i * 0.5},800,2800000"
                    for i in range(10)
                ]
            return httpx.Response(200, json={"data": {"klines": klines}})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    global_svc = GlobalMarketService(http_client=mock_client)

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=tmp_path / "empty_uni.yaml",
        strategies_path=settings.strategies_file,
        global_market_service=global_svc,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    # 1) Latest global snapshot
    r_live = client.get("/api/markets/global")
    assert r_live.status_code == 200, r_live.text
    live = r_live.json()
    assert live["is_historical"] is False
    assert len(live["groups"]) == 6
    assert len(live["available_dates"]) == 27
    szzs = next(x for x in live["items"] if x["id"] == "SZZS")
    assert szzs["price"] == 3606.49
    assert len(szzs["sparkline"]) >= 10
    xau = next(x for x in live["items"] if x["id"] == "XAU")
    assert xau["price"] == 3665.02 and xau["research_symbol"] == "GLD.US"
    # Verify sentiment gauges (CNN + Crypto Fear & Greed) & derived macro ratios
    gauge_ids = {g["id"] for g in live["sentiment_gauges"]}
    assert gauge_ids == {"CNN_FNG", "CRYPTO_FNG"}
    ratio_ids = {r["id"] for r in live["macro_ratios"]}
    assert ratio_ids == {"GOLD_SILVER_RATIO", "US_CN_SPREAD"}
    econ_map = {r["id"]: r for r in live["macro_economy"]}
    assert set(econ_map.keys()) == {
        "US_CPI", "US_PPI", "CN_CPI", "CN_PPI",
        "US_FED_RATE", "CN_M2", "CN_PMI", "US_PMI",
    }
    assert econ_map["US_CPI"]["value"] == "3.7%"
    assert econ_map["CN_CPI"]["value"] == "0.7%"
    assert econ_map["CN_PPI"]["value"] == "5.7%"
    assert econ_map["US_FED_RATE"]["value"] == "3.75~4.00%"
    assert econ_map["CN_PMI"]["value"] == "49.3"
    assert econ_map["US_PMI"]["value"] == "55.5"
    gs_ratio = next(r for r in live["macro_ratios"] if r["id"] == "GOLD_SILVER_RATIO")
    assert gs_ratio["value"] == "83.5"  # 3665.02 / 43.9

    # 2) Historical timeline replay
    r_hist = client.get("/api/markets/global", params={"as_of": "2026-11-15"})
    assert r_hist.status_code == 200, r_hist.text
    hist = r_hist.json()
    assert hist["is_historical"] is True
    assert hist["as_of"] == "2026-11-15"
    szzs_hist = next(x for x in hist["items"] if x["id"] == "SZZS")
    assert szzs_hist["actual_date"] == "2026-11-15"
    assert szzs_hist["price"] == 3525.0
    # Derived macro ratios also replay historically from as_of close prices
    hist_ratios = {r["id"]: r for r in hist["macro_ratios"]}
    assert "GOLD_SILVER_RATIO" in hist_ratios
    assert hist_ratios["US_CN_SPREAD"]["value"] == "+2.40%"  # 4.3 - 1.9

    # 3) Multi-period K-line (day, 1h, and intraday_only 5m) + Python common indicators
    r_day = client.get("/api/markets/global/kline", params={"asset_id": "XAU", "period": "day", "indicators": "ma,macd"})
    assert r_day.status_code == 200, r_day.text
    assert r_day.json()["count"] == 27
    assert "ma_5" in r_day.json()["indicators"]
    assert "macd_hist" in r_day.json()["indicators"]

    r_1h = client.get("/api/markets/global/kline", params={"asset_id": "SZZS", "period": "1h"})
    assert r_1h.status_code == 200
    assert r_1h.json()["count"] == 6

    r_5m = client.get("/api/markets/global/kline", params={"asset_id": "SZZS", "period": "5m", "intraday_only": "true"})
    assert r_5m.status_code == 200
    # Filtered cleanly to latest trading day (2026-11-27 = 10 bars, excluding 2026-11-26)
    assert r_5m.json()["count"] == 10

    # 4) Global market favorites persisted in cairn_state.sqlite (deduped & ordered)
    r_fav0 = client.get("/api/markets/global/favorites")
    assert r_fav0.status_code == 200 and r_fav0.json()["items"] == []

    r_fav_put = client.put(
        "/api/markets/global/favorites",
        json={"items": ["XAU", "SPX", "XAU", "SZZS"]},
    )
    assert r_fav_put.status_code == 200, r_fav_put.text
    assert r_fav_put.json()["items"] == ["XAU", "SPX", "SZZS"]
    assert state_db.list_favorites("global_markets") == ["XAU", "SPX", "SZZS"]

    r_fav_get = client.get("/api/markets/global/favorites")
    assert r_fav_get.status_code == 200
    assert r_fav_get.json()["items"] == ["XAU", "SPX", "SZZS"]

    # 5) Macro/Sentiment historical trend series API (CNN, Crypto, Gold/Silver ratio, US-CN 10Y spread)
    r_cnn = client.get("/api/markets/global/macro-history", params={"indicator_id": "CNN_FNG"})
    assert r_cnn.status_code == 200, r_cnn.text
    d_cnn = r_cnn.json()
    assert len(d_cnn["points"]) == 3 and d_cnn["summary"]["latest"] == 56.4

    r_cnn_hist = client.get(
        "/api/markets/global/macro-history",
        params={"indicator_id": "CNN_FNG", "as_of": "2026-11-15"},
    )
    assert r_cnn_hist.status_code == 200
    assert len(r_cnn_hist.json()["points"]) == 2

    r_gsr = client.get("/api/markets/global/macro-history", params={"indicator_id": "GOLD_SILVER_RATIO"})
    assert r_gsr.status_code == 200 and len(r_gsr.json()["points"]) == 27

    r_spread = client.get("/api/markets/global/macro-history", params={"indicator_id": "US_CN_SPREAD"})
    assert r_spread.status_code == 200 and len(r_spread.json()["points"]) == 27
    assert r_spread.json()["summary"]["latest"] == 2.4

    r_cpi = client.get("/api/markets/global/macro-history", params={"indicator_id": "US_CPI"})
    assert r_cpi.status_code == 200, r_cpi.text
    d_cpi = r_cpi.json()
    assert len(d_cpi["points"]) == 2
    assert d_cpi["points"][-1]["cpi"] == 3.7 and d_cpi["points"][-1]["core_cpi"] == 2.6

    r_usppi = client.get("/api/markets/global/macro-history", params={"indicator_id": "US_PPI"})
    assert r_usppi.status_code == 200, r_usppi.text
    usppi_sep = next(p for p in r_usppi.json()["points"] if p["date"] == "2026-09-01")
    assert usppi_sep["scissors"] == 2.2  # 4.8 - 2.6

    for mid in ("CN_CPI", "CN_PPI", "US_FED_RATE", "CN_M2", "CN_PMI", "US_PMI"):
        r_m = client.get("/api/markets/global/macro-history", params={"indicator_id": mid})
        assert r_m.status_code == 200, f"{mid}: {r_m.text}"
        assert len(r_m.json()["points"]) >= 1


def test_ops_error_log_db_isolation_pruning_and_api(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone
    import httpx
    from cairn.data.ops_log import OpsLogDatabase
    from cairn.service.global_market_service import GlobalMarketService

    ops_db = OpsLogDatabase(tmp_path / "data" / "cairn_ops.sqlite", default_retention_days=30)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    ops_db.record_api_error(
        source="eastmoney",
        endpoint="/old",
        method="GET",
        status_code=503,
        error_type="HTTPStatusError",
        message="expired error",
        created_at=old_ts,
    )
    ops_db.record_api_error(
        source="eastmoney",
        endpoint="/recent",
        method="GET",
        status_code=504,
        error_type="TimeoutException",
        message="recent upstream timeout",
    )
    pruned = ops_db.prune_old_errors(retention_days=30)
    assert pruned == 1
    assert len(ops_db.list_api_errors()) == 1

    # Verify failing CNN/Crypto upstream + 5xx API route record to isolated cairn_ops.sqlite
    def _failing_handler(request: httpx.Request) -> httpx.Response:
        if "fearandgreed/graphdata" in str(request.url):
            return httpx.Response(503, text="cnn down")
        return httpx.Response(502, text="bad gateway")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_failing_handler))
    global_svc = GlobalMarketService(http_client=mock_client, ops_log=ops_db)

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        ops_log_db=ops_db,
        universe_path=tmp_path / "empty_uni.yaml",
        strategies_path=settings.strategies_file,
        global_market_service=global_svc,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r_fail = client.get("/api/markets/global")
    assert r_fail.status_code == 503

    r_ops = client.get("/api/ops/errors")
    assert r_ops.status_code == 200, r_ops.text
    ops_payload = r_ops.json()
    sources = {item["source"] for item in ops_payload["items"]}
    assert "web_api" in sources
    assert "eastmoney" in sources
    assert (tmp_path / "data" / "cairn_ops.sqlite").is_file()


def test_global_markets_eastmoney_disconnect_failover_and_cooldown(tmp_path: Path) -> None:
    import httpx
    from cairn.service.global_market_service import GlobalMarketService

    ulist_calls = 0
    push2his_kline_calls = 0

    def _failover_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ulist_calls, push2his_kline_calls
        url = str(request.url)
        if "ulist.np/get" in url:
            ulist_calls += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if "push2his.eastmoney.com/api/qt/stock/kline/get" in url:
            push2his_kline_calls += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if "hq.sinajs.cn/list=" in url:
            return httpx.Response(
                200,
                text="\n".join(
                    [
                        'var hq_str_s_sh000001="上证指数,3674.49,68.0,1.89,6439709,109482026";',
                        'var hq_str_rt_hkHSTECH="HSTECH,恒生科技指数,3679.48,3616.79,3686.18,3587.45,3671.79,55.0,1.52";',
                        'var hq_str_gb_$inx="标普500指数,7297.49,1.60,2026-11-28,114.71,7262.61,7304.10,7211.46";',
                        'var hq_str_hf_XAU="3661.48,3665.02,3661.48,3661.80,3704.27,3646.53,19:00:00,3665.02,3654.39";',
                        'var hq_str_hf_XAG="44.00,43.50,44.00,44.05,44.97,43.61,19:00:00,43.50,43.76";',
                        'var hq_str_hf_HG="559.60,0,559.70,559.80,565.30,556.80,19:00:00,560.05,560.70";',
                        'var hq_str_fx_susdcnh="19:00:00,6.6542,6.6543,6.6551,52,6.6559,6.6568,6.6516,6.6542";',
                    ]
                ),
            )
        if "GlobalFuturesService.getGlobalFuturesDailyKLine" in url:
            return httpx.Response(
                200,
                text='x=([{"date":"2026-11-26","open":"3600","high":"3660","low":"3590","close":"3650","volume":"100"},{"date":"2026-11-27","open":"3650","high":"3704","low":"3646","close":"3661.48","volume":"120"}]);',
            )
        if "NewForexService.getDayKLine" in url:
            return httpx.Response(
                200,
                text='x=("2026-11-26,6.66,6.65,6.67,6.655,|2026-11-27,6.655,6.651,6.657,6.654");',
            )
        if "CN_MarketDataService.getKLineData" in url:
            return httpx.Response(
                200,
                text='x=([{"day":"2026-11-27 10:30:00","open":"3600","high":"3625","low":"3595","close":"3620","volume":"500"},{"day":"2026-11-27 11:30:00","open":"3620","high":"3655","low":"3615","close":"3650","volume":"600"},{"day":"2026-11-27 15:00:00","open":"3650","high":"3675","low":"3645","close":"3674.49","volume":"700"}]);',
            )
        if "US_MinKService.getMinK" in url:
            return httpx.Response(
                200,
                text='x=([{"d":"2026-11-27 10:30:00","o":"7250","h":"7280","l":"7240","c":"7275","v":"500"},{"d":"2026-11-27 11:30:00","o":"7275","h":"7304","l":"7270","c":"7297.49","v":"600"}]);',
            )
        if "web.ifzq.gtimg.cn" in url:
            param = request.url.params.get("param", "")
            sym = param.split(",")[0]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        sym: {
                            "day": [
                                ["2026-11-26", "3500.0", "3550.0", "3560.0", "3490.0", "10000"],
                                ["2026-11-27", "3550.0", "3671.79", "3680.0", "3540.0", "12000"],
                            ]
                        }
                    },
                },
            )
        if "datacenter-web.eastmoney.com" in url:
            if request.url.params.get("reportName") == "RPTA_WEB_TREASURYYIELD":
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "data": [
                                {"SOLAR_DATE": "2026-11-27 00:00:00", "EMM00166466": 1.58, "EMG00001310": 4.92},
                                {"SOLAR_DATE": "2026-11-26 00:00:00", "EMM00166466": 1.60, "EMG00001310": 4.93},
                            ]
                        }
                    },
                )
            return httpx.Response(200, json={"result": {"data": []}})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_failover_handler))
    global_svc = GlobalMarketService(http_client=mock_client, eastmoney_cooldown_seconds=300.0)

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=tmp_path / "empty_uni.yaml",
        strategies_path=settings.strategies_file,
        global_market_service=global_svc,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r1 = client.get("/api/markets/global")
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["quote_source"] == "sina_fallback"
    assert body["warning"] is None
    assert len(body["available_dates"]) >= 2
    szzs = next(x for x in body["items"] if x["id"] == "SZZS")
    assert szzs["price"] == 3674.49
    hstech = next(x for x in body["items"] if x["id"] == "HSTECH")
    assert hstech["price"] == 3671.79 and len(hstech["sparkline"]) >= 2
    cn10y = next(x for x in body["items"] if x["id"] == "CN10Y")
    assert cn10y["price"] == 1.58 and len(cn10y["sparkline"]) >= 2
    hg = next(x for x in body["items"] if x["id"] == "HG")
    assert hg["price"] == 5.596
    assert ulist_calls == 1

    # Second call with force_refresh=true must NOT re-hit blocked ulist.np/get during cooldown
    r2 = client.get("/api/markets/global", params={"force_refresh": "true"})
    assert r2.status_code == 200
    assert ulist_calls == 1

    # Multi-period K-lines also fail over seamlessly when push2his kline/get disconnects
    r_k_1h = client.get("/api/markets/global/kline", params={"asset_id": "SZZS", "period": "1h"})
    assert r_k_1h.status_code == 200 and r_k_1h.json()["count"] == 3
    r_k_spx_1h = client.get("/api/markets/global/kline", params={"asset_id": "SPX", "period": "1h"})
    assert r_k_spx_1h.status_code == 200 and r_k_spx_1h.json()["count"] == 2
    r_k_hstech = client.get("/api/markets/global/kline", params={"asset_id": "HSTECH", "period": "day"})
    assert r_k_hstech.status_code == 200 and r_k_hstech.json()["count"] == 2
    r_k_cn10y = client.get("/api/markets/global/kline", params={"asset_id": "CN10Y", "period": "day"})
    assert r_k_cn10y.status_code == 200 and r_k_cn10y.json()["count"] == 2
    assert push2his_kline_calls <= 8


def test_global_markets_partial_degradation_when_live_quotes_all_fail(tmp_path: Path) -> None:
    import httpx
    from cairn.service.global_market_service import GlobalMarketService

    def _partial_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "datacenter-web.eastmoney.com" in url:
            if request.url.params.get("reportName") == "RPTA_WEB_TREASURYYIELD":
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "data": [
                                {"SOLAR_DATE": "2026-11-27 00:00:00", "EMM00166466": 1.58, "EMG00001310": 4.92},
                            ]
                        }
                    },
                )
            if request.url.params.get("reportName") == "RPT_ECONOMY_CPI":
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_SEQUENTIAL": 0.0}]}},
                )
            return httpx.Response(200, json={"result": {"data": []}})
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_partial_handler))
    global_svc = GlobalMarketService(http_client=mock_client)

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=tmp_path / "empty_uni.yaml",
        strategies_path=settings.strategies_file,
        global_market_service=global_svc,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r = client.get("/api/markets/global")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["warning"] and "降级" in body["warning"]
    cn10y = next(x for x in body["items"] if x["id"] == "CN10Y")
    assert cn10y["price"] == 1.58
    assert any(m["id"] == "CN_CPI" for m in body["macro_economy"])


async def test_monitor_sse_stream_exits_immediately_on_shutdown(tmp_path: Path) -> None:
    import asyncio
    import time
    import httpx

    cfg = CairnSettings(cairn_data_dir=tmp_path / "data")
    state_db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path / "data", state_db)
    uni_path = tmp_path / "universe.yaml"
    strat_path = tmp_path / "strategies.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    web_app = create_app(
        settings=cfg,
        state_db=state_db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
        dist_dir=tmp_path / "no_dist",
    )

    t0 = time.monotonic()

    async def _trigger_shutdown_soon() -> None:
        await asyncio.sleep(0.25)
        web_app.state.signal_shutdown()

    trigger_task = asyncio.create_task(_trigger_shutdown_soon())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_app), base_url="http://test") as ac:
            resp = await ac.get("/api/monitor/stream", params={"interval": 30.0})
    finally:
        await trigger_task

    elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    assert "event: snapshot" in resp.text
    assert elapsed < 3.0, f"SSE stream hung on shutdown ({elapsed:.2f}s)"


def test_spa_deep_routes_fallback_and_api_404(tmp_path: Path) -> None:
    """All workspace client routes return index.html while unknown /api paths still 404."""
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'>cairn-spa</div>", encoding="utf-8")
    (assets / "app.js").write_text("console.log('ok');", encoding="utf-8")

    cfg = CairnSettings(data_dir=tmp_path / "data")
    state_db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path / "data", state_db)
    uni_path = tmp_path / "universe.yaml"
    strat_path = tmp_path / "strategies.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    web_app = create_app(
        settings=cfg,
        state_db=state_db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
        dist_dir=dist,
    )
    client = TestClient(web_app)

    for route_path in [
        "/",
        "/markets",
        "/markets?group=us&asset=SPX",
        "/research?symbol=700.HK&period=day",
        "/intel?view=macro_csi300",
        "/backtest?symbol=NVDA.US&strategy=ema_cross&p.fast_period=7",
        "/portfolio?strategy=macro_all_weather&allocs=510300.SH:50,159915.SZ:50",
        "/compare?mode=symbols&strategy=vwap_reversion",
        "/grid?symbol=700.HK&metric=sharpe_ratio",
        "/monitor?tab=events&market=HK",
        "/cache?symbol=700.HK&period=1h",
        "/ops?hours=72&market=CN",
        "/system",
    ]:
        r = client.get(route_path)
        assert r.status_code == 200, f"expected 200 for {route_path}"
        assert "cairn-spa" in r.text
        assert "no-store" in r.headers.get("cache-control", "")

    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/api").status_code == 404
    assert client.get("/api/does-not-exist").status_code == 404


async def test_global_markets_macro_economy_retry_concurrency_and_cache_resilience(tmp_path: Path) -> None:
    """Eastmoney macro fetches bound concurrency, retry transient ReadTimeouts, preserve cache, and avoid empty pinning."""
    import asyncio
    import httpx

    from cairn.data.ops_log import OpsLogDatabase
    from cairn.service.global_market_service import GlobalMarketService

    ops_db = OpsLogDatabase(tmp_path / "data" / "cairn_ops.sqlite")
    in_flight = 0
    max_in_flight = 0
    macro_calls = 0
    ppi_attempts = 0
    fail_ppi_permanently = False
    fail_all = False

    async def _macro_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight, macro_calls, ppi_attempts
        url = str(request.url)
        if "datacenter-web.eastmoney.com" not in url:
            if "ulist.np/get" in url:
                return httpx.Response(200, json={"data": {"diff": [{"f13": 1, "f12": "000001", "f2": 3600.0, "f3": 0.5, "f4": 18.0, "f15": 3610.0, "f16": 3590.0, "f17": 3595.0, "f18": 3582.0}]}})
            return httpx.Response(200, json={"data": {"klines": []}})

        report = request.url.params.get("reportName", "")
        if report == "RPTA_WEB_TREASURYYIELD":
            return httpx.Response(200, json={"result": {"data": []}})

        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        macro_calls += 1
        try:
            await asyncio.sleep(0.01)
            if fail_all:
                raise httpx.ReadTimeout("simulated cold-start timeout")
            if report == "RPT_ECONOMY_PPI":
                ppi_attempts += 1
                if fail_ppi_permanently or ppi_attempts == 1:
                    raise httpx.ReadTimeout("simulated transient PPI timeout")
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASE_SAME": -1.8}]}},
                )
            if report == "RPT_ECONOMY_CPI":
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_SEQUENTIAL": 0.1}]}},
                )
            if report == "RPT_ECONOMY_CURRENCY_SUPPLY":
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASIC_CURRENCY_SAME": 7.5, "CURRENCY_SAME": -2.0}]}},
                )
            if report == "RPT_ECONOMY_PMI":
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "MAKE_INDEX": 50.2, "NMAKE_INDEX": 51.0}]}},
                )
            if report == "RPT_ECONOMICVALUE_USA":
                return httpx.Response(
                    200,
                    json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 3.5}]}},
                )
            return httpx.Response(200, json={"result": {"data": []}})
        finally:
            in_flight -= 1

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_macro_handler))
    svc = GlobalMarketService(
        http_client=mock_client,
        ops_log=ops_db,
        macro_max_concurrency=4,
        macro_retry_attempts=2,
        macro_retry_backoff_seconds=0.0,
    )

    # 1) Cold-start all-fail must NOT pin empty bundle in cache
    fail_all = True
    empty_bundle = await svc._fetch_macro_economy_bundle(force_refresh=False)
    assert all(not rows for rows in empty_bundle.values())
    assert svc._macro_econ_cache is None

    # 2) Recovery: 1st PPI attempt times out, retry succeeds -> 0 new ops errors & concurrency <= 4
    fail_all = False
    errors_before_recovery = len(ops_db.list_api_errors())
    max_in_flight = 0
    bundle = await svc._fetch_macro_economy_bundle(force_refresh=False)
    assert max_in_flight <= 4
    assert ppi_attempts == 2
    assert len(bundle["CN_PPI"]) == 1 and bundle["CN_PPI"][0]["ppi"] == -1.8
    assert all(bool(rows) for rows in bundle.values())
    assert len(ops_db.list_api_errors()) == errors_before_recovery

    # 3) Warm complete monthly cache must NOT be bypassed by get_snapshot(force_refresh=True)
    calls_before_snap = macro_calls
    await svc.get_snapshot(force_refresh=True)
    assert macro_calls == calls_before_snap

    # 4) Explicit force_refresh where PPI fails permanently logs once & preserves previously cached CN_PPI
    fail_ppi_permanently = True
    errors_before_perm = len(ops_db.list_api_errors())
    refreshed = await svc._fetch_macro_economy_bundle(force_refresh=True)
    assert len(refreshed["CN_PPI"]) == 1 and refreshed["CN_PPI"][0]["ppi"] == -1.8
    assert len(ops_db.list_api_errors()) == errors_before_perm + 1
    await mock_client.aclose()


async def test_global_markets_split_endpoints_disk_cache_and_swr(tmp_path: Path) -> None:
    """Split quotes/timeline/macro endpoints avoid cross-blocking, persist to disk, and support SWR refresh."""
    import asyncio
    import json
    import time
    import httpx

    from cairn.service.global_market_service import GlobalMarketService

    counts = {"quotes": 0, "kline": 0, "macro": 0, "sentiment": 0}
    quote_price = 3600.0

    async def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "ulist.np/get" in url:
            counts["quotes"] += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "diff": [
                            {"f13": 1, "f12": "000001", "f2": quote_price, "f3": 0.5, "f4": 18.0, "f15": 3620.0, "f16": 3590.0, "f17": 3595.0, "f18": 3582.0},
                            {"f13": 122, "f12": "XAU", "f2": 3665.0, "f3": 1.1, "f4": 40.0, "f15": 3680.0, "f16": 3620.0, "f17": 3630.0, "f18": 3625.0},
                            {"f13": 122, "f12": "XAG", "f2": 43.9, "f3": 1.5, "f4": 0.65, "f15": 44.2, "f16": 43.1, "f17": 43.3, "f18": 43.25},
                            {"f13": 171, "f12": "US10Y", "f2": 4.3, "f3": 0.2, "f4": 0.01, "f15": 4.35, "f16": 4.25, "f17": 4.29, "f18": 4.29},
                            {"f13": 171, "f12": "CN10Y", "f2": 1.9, "f3": -0.1, "f4": -0.01, "f15": 1.92, "f16": 1.88, "f17": 1.91, "f18": 1.91},
                        ]
                    }
                },
            )
        if "stock/kline/get" in url:
            counts["kline"] += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "klines": [
                            "2026-11-14,3500,3510,3520,3490,1000,3500000",
                            "2026-11-15,3510,3525,3530,3505,1100,3800000",
                            "2026-11-16,3525,3580,3590,3520,1200,4200000",
                        ]
                    }
                },
            )
        if "fearandgreed" in url:
            counts["sentiment"] += 1
            return httpx.Response(
                200,
                json={
                    "fear_and_greed": {"score": 61.2, "rating": "greed", "previous_close": 58.0, "previous_1_week": 54.0},
                    "fear_and_greed_historical": {"data": [{"x": 1794700800000, "y": 60.0, "rating": "greed"}]},
                },
            )
        if "alternative.me" in url:
            counts["sentiment"] += 1
            return httpx.Response(
                200,
                json={"data": [{"value": "70", "value_classification": "Greed", "timestamp": "1794700800"}]},
            )
        if "datacenter-web.eastmoney.com" in url:
            counts["macro"] += 1
            report = request.url.params.get("reportName", "")
            if report == "RPT_ECONOMY_CPI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_SEQUENTIAL": 0.1}]}})
            if report == "RPT_ECONOMY_PPI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASE_SAME": -1.5}]}})
            if report == "RPT_ECONOMY_CURRENCY_SUPPLY":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASIC_CURRENCY_SAME": 7.4, "CURRENCY_SAME": -1.8}]}})
            if report == "RPT_ECONOMY_PMI":
                return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "MAKE_INDEX": 50.3, "NMAKE_INDEX": 51.2}]}})
            return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 3.4}]}})
        return httpx.Response(200, json={})

    cache_file = tmp_path / "data" / "cache" / "global_markets_cache.json"
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    svc1 = GlobalMarketService(
        cache_path=cache_file,
        http_client=mock_client,
        quote_ttl_seconds=30.0,
        daily_history_ttl_seconds=3600.0,
        sentiment_ttl_seconds=1800.0,
        macro_econ_ttl_seconds=3600.0,
        macro_retry_backoff_seconds=0.0,
    )

    # 1) /quotes only touches quotes endpoint (0 kline, 0 macro, 0 sentiment) and computes ratios immediately
    q_snap = await svc1.get_quotes_snapshot()
    assert counts["quotes"] == 1
    assert counts["kline"] == 0 and counts["macro"] == 0 and counts["sentiment"] == 0
    assert q_snap["has_sparklines"] is False
    assert {r["id"] for r in q_snap["macro_ratios"]} == {"GOLD_SILVER_RATIO", "US_CN_SPREAD"}
    assert next(it for it in q_snap["items"] if it["id"] == "SZZS")["price"] == 3600.0

    # 2) /macro only touches sentiment + macro (0 extra quotes/kline)
    m_snap = await svc1.get_macro_snapshot()
    assert counts["kline"] == 0
    assert len(m_snap["sentiment_gauges"]) == 2
    assert len(m_snap["macro_economy"]) == 8

    # 3) /timeline returns available_dates + sparklines in live mode and full items in as_of mode
    t_live = await svc1.get_timeline_snapshot()
    assert t_live["is_historical"] is False
    assert t_live["available_dates"] == ["2026-11-14", "2026-11-15", "2026-11-16"]
    assert len(t_live["sparklines"]["SZZS"]) == 3

    t_hist = await svc1.get_timeline_snapshot(as_of="2026-11-15")
    assert t_hist["is_historical"] is True
    assert next(it for it in t_hist["items"] if it["id"] == "SZZS")["price"] == 3525.0

    # Wait for async disk persistence task to flush cleanly
    if svc1._persist_task is not None:
        await svc1._persist_task
    assert cache_file.exists()

    # 4) Cold-restarted service instance loads disk cache with ZERO upstream HTTP calls
    counts_before_restart = dict(counts)
    svc2 = GlobalMarketService(
        cache_path=cache_file,
        http_client=mock_client,
        quote_ttl_seconds=30.0,
        daily_history_ttl_seconds=3600.0,
        sentiment_ttl_seconds=1800.0,
        macro_econ_ttl_seconds=3600.0,
    )
    q2 = await svc2.get_quotes_snapshot()
    t2 = await svc2.get_timeline_snapshot()
    m2 = await svc2.get_macro_snapshot()
    assert counts == counts_before_restart
    assert q2["stale"] is False
    assert q2["has_sparklines"] is True
    assert t2["available_dates"] == ["2026-11-14", "2026-11-15", "2026-11-16"]
    assert len(m2["macro_economy"]) == 8

    # 5) Stale disk cache triggers SWR: returns immediately with stale=True while refreshing in background
    disk_raw = json.loads(cache_file.read_text(encoding="utf-8"))
    disk_raw["quotes"]["saved_at"] = time.time() - 120.0
    cache_file.write_text(json.dumps(disk_raw), encoding="utf-8")

    quote_price = 3655.0
    svc3 = GlobalMarketService(
        cache_path=cache_file,
        http_client=mock_client,
        quote_ttl_seconds=30.0,
    )
    swr_first = await svc3.get_quotes_snapshot()
    assert swr_first["stale"] is True
    assert next(it for it in swr_first["items"] if it["id"] == "SZZS")["price"] == 3600.0

    # Let the background SWR task finish and verify subsequent read gets fresh 3655.0
    bg_task = svc3._bg_tasks.get("quotes")
    if bg_task is not None:
        await bg_task
    swr_second = await svc3.get_quotes_snapshot()
    assert swr_second["stale"] is False
    assert next(it for it in swr_second["items"] if it["id"] == "SZZS")["price"] == 3655.0

    await svc1.aclose()
    await svc2.aclose()
    await svc3.aclose()

    # 6) Verify FastAPI routes for the 3 split endpoints work end-to-end
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "app_data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    svc_api = GlobalMarketService(cache_path=cache_file, http_client=mock_client)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=tmp_path / "empty_uni.yaml",
        strategies_path=settings.strategies_file,
        global_market_service=svc_api,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    with TestClient(app) as client:
        rq = client.get("/api/markets/global/quotes")
        assert rq.status_code == 200, rq.text
        assert len(rq.json()["groups"]) == 6
        rt = client.get("/api/markets/global/timeline")
        assert rt.status_code == 200, rt.text
        assert len(rt.json()["available_dates"]) == 3
        rm = client.get("/api/markets/global/macro")
        assert rm.status_code == 200, rm.text
        assert len(rm.json()["macro_economy"]) == 8

    await mock_client.aclose()


def test_temperature_sentiment_ratio_and_macro_deltas() -> None:
    """Verify scientific prev-period & 1-week deltas across market temperatures, sentiment gauges, ratios, and macro cards."""
    from cairn.service.global_market_service import GlobalMarketService
    from cairn.service.news_service import _attach_temperature_deltas

    # 1) Market temperature: prev trading day & 1-week delta
    temp_hist = [
        {"date": "2026-11-23", "temperature": 30, "valuation": 35, "sentiment": 25},
        {"date": "2026-11-25", "temperature": 33, "valuation": 36, "sentiment": 30},
        {"date": "2026-12-01", "temperature": 35, "valuation": 38, "sentiment": 32},
        {"date": "2026-12-02", "temperature": 37, "valuation": 39, "sentiment": 34},
    ]
    enriched = _attach_temperature_deltas(
        {"market": "HK", "temperature": 37, "valuation": 39, "sentiment": 34, "timestamp": "2026-12-02T08:00:00+00:00"},
        temp_hist,
    )
    assert enriched["delta"] == 2
    assert enriched["prev_temperature"] == 35
    assert enriched["prev_date"] == "2026-12-01"
    assert enriched["week_delta"] == 4
    assert enriched["week_temperature"] == 33

    # 2) Historical sentiment gauges: prev-day & 1-week delta
    sent_hist = {
        "CNN_FNG": [
            {"date": "2026-11-24", "score": 21.0, "status": "极度恐慌"},
            {"date": "2026-12-01", "score": 35.0, "status": "恐慌"},
            {"date": "2026-12-02", "score": 32.8, "status": "恐慌"},
        ],
        "CRYPTO_FNG": [
            {"date": "2026-11-25", "score": 18.0, "status": "极度恐慌"},
            {"date": "2026-12-01", "score": 12.0, "status": "极度恐慌"},
            {"date": "2026-12-02", "score": 12.0, "status": "极度恐慌"},
        ],
    }
    gauges = GlobalMarketService._build_historical_sentiment_gauges(sent_hist, "2026-12-02")
    cnn = next(g for g in gauges if g["id"] == "CNN_FNG")
    btc = next(g for g in gauges if g["id"] == "CRYPTO_FNG")
    assert cnn["delta"] == -2.2 and cnn["week_delta"] == 11.8
    assert btc["delta"] == 0.0 and btc["week_delta"] == -6.0

    # 3) Derived macro ratios: Gold/Silver ratio & US-CN 10Y spread (bp) + 1-week delta
    items = [
        {"id": "XAU", "price": 3653.0, "prev_close": 3620.0, "actual_date": "2026-12-02"},
        {"id": "XAG", "price": 44.51, "prev_close": 44.51, "actual_date": "2026-12-02"},
        {"id": "US10Y", "price": 5.06, "prev_close": 5.02, "actual_date": "2026-12-02"},
        {"id": "CN10Y", "price": 1.55, "prev_close": 1.55, "actual_date": "2026-12-02"},
    ]
    daily_map = {
        "XAU": [{"date": "2026-11-24", "close": 3500.0}, {"date": "2026-12-02", "close": 3653.0}],
        "XAG": [{"date": "2026-11-24", "close": 43.75}, {"date": "2026-12-02", "close": 44.51}],
        "US10Y": [{"date": "2026-11-24", "close": 4.94}, {"date": "2026-12-02", "close": 5.06}],
        "CN10Y": [{"date": "2026-11-24", "close": 1.55}, {"date": "2026-12-02", "close": 1.55}],
    }
    ratios = GlobalMarketService._compute_macro_ratios(items, daily_map=daily_map)
    gsr = next(r for r in ratios if r["id"] == "GOLD_SILVER_RATIO")
    spread = next(r for r in ratios if r["id"] == "US_CN_SPREAD")
    assert gsr["delta_text"] == "+0.7" and gsr["week_delta_text"] == "+2.1"
    assert spread["delta_text"] == "+4bp" and spread["week_delta_text"] == "+12bp"

    # 4) Monthly CN/US macro cards: MoM deltas & Fed bp formatting
    macro_bundle = {
        "US_CPI": [
            {"date": "2026-09-01", "month": "2026-09", "cpi": 3.5, "core_cpi": 3.2},
            {"date": "2026-10-01", "month": "2026-10", "cpi": 3.7, "core_cpi": 3.3},
        ],
        "US_FED_RATE": [
            {"date": "2026-09-01", "month": "2026-09", "upper": 4.25, "lower": 4.0},
            {"date": "2026-10-01", "month": "2026-10", "upper": 4.0, "lower": 3.75},
        ],
        "CN_PMI": [
            {"date": "2026-09-01", "month": "2026-09", "mfg": 49.7, "svc": 50.8},
            {"date": "2026-10-01", "month": "2026-10", "mfg": 50.3, "svc": 51.2},
        ],
    }
    cards = {c["id"]: c for c in GlobalMarketService._build_macro_economy_cards(macro_bundle, None)}
    assert cards["US_CPI"]["delta_text"] == "+0.2%" and cards["US_CPI"]["delta_label"] == "较上月"
    assert cards["US_FED_RATE"]["delta_text"] == "-25bp" and cards["US_FED_RATE"]["delta_label"] == "较上期"
    assert cards["CN_PMI"]["delta_text"] == "+0.6" and cards["CN_PMI"]["delta_label"] == "较上月"


def test_global_market_overseas_intraday_timezone_parsing() -> None:
    """US Sina/Eastmoney intraday timestamps (America/New_York) must convert accurately to UTC -> Beijing (+13h EST / +12h EDT)."""
    from zoneinfo import ZoneInfo

    from cairn.core.models import Period
    from cairn.service.global_market_service import (
        ASSETS_BY_ID,
        NEW_YORK_TZ,
        SHANGHAI_TZ,
        _parse_eastmoney_kline_rows,
        _parse_sina_intraday_bars,
    )

    spx = ASSETS_BY_ID["SPX"]
    szzs = ASSETS_BY_ID["SZZS"]

    # Winter EST (UTC-5): US 2026-12-02 12:50 -> UTC 2026-12-02 17:50 -> Beijing 2026-12-03 01:50
    sina_us_payload = 'x=([{"d":"2026-12-02 12:50:00","o":"7418.88","h":"7419.26","l":"7417.05","c":"7419.26","v":"20388000"}]);'
    us_bars = _parse_sina_intraday_bars(sina_us_payload, spx, Period.MIN_5, source_tz=NEW_YORK_TZ)
    assert len(us_bars) == 1
    assert us_bars[0].timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-03 01:50"

    # Eastmoney US intraday 5m also uses New York local time; daily stays calendar date
    em_us_5m = _parse_eastmoney_kline_rows(
        ["2026-12-02 12:50,7418.88,7419.26,7419.26,7417.05,20388000,0"],
        spx,
        Period.MIN_5,
    )
    assert em_us_5m[0].timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-03 01:50"

    # Summer EDT (UTC-4): US 2026-07-15 10:00 -> Beijing 2026-07-15 22:00
    em_us_summer = _parse_eastmoney_kline_rows(
        ["2026-07-15 10:00,7000,7010,7015,6995,1000,0"],
        spx,
        Period.MIN_5,
    )
    assert em_us_summer[0].timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M") == "2026-07-15 22:00"

    # CN intraday stays Beijing time unchanged
    em_cn_5m = _parse_eastmoney_kline_rows(
        ["2026-12-02 14:55,3600,3605,3610,3598,5000,0"],
        szzs,
        Period.MIN_5,
    )
    assert em_cn_5m[0].timestamp.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M") == "2026-12-02 14:55"





