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

