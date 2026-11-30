"""Unit tests for Signal.target_weight partial rebalancing, EtfFlowRegimeStrategy, and PortfolioBacktestEngine."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.market_rules import get_market_rule
from cairn.backtest.portfolio import PortfolioAllocation, PortfolioBacktestEngine
from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period, Signal, SignalSide
from cairn.data.tushare import EXTRA_BROAD_INDICES, EXTRA_FLAGSHIP_ETFS, MacroDataStore
from cairn.strategy import STRATEGY_REGISTRY, create_strategy
from cairn.strategy.base import BaseStrategy, StrategyContext
from cairn.strategy.builtins.etf_flow_regime import EtfFlowRegimeStrategy
from cairn.web.app import create_app


class TargetWeightScriptedStrategy(BaseStrategy):
    """Emits predetermined target_weight transitions on specific bar indices."""

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        idx = len(ctx.history(bar.symbol)) - 1
        schedule: dict[int, float] = self.params.get("weights", {})
        if idx not in schedule:
            return []
        tw = schedule[idx]
        prev_w = float(ctx.state.get(f"prev_w:{bar.symbol}", 0.0))
        ctx.state[f"prev_w:{bar.symbol}"] = tw
        side = SignalSide.BUY if tw >= prev_w else SignalSide.SELL
        return [self.make_signal(bar, side, reason=f"target={tw:.2f}", target_weight=tw)]


def _daily_bars(symbol: str, prices: list[float], start: datetime | None = None) -> list[Bar]:
    mkt = Market.from_symbol(symbol)
    base = start or datetime(2025, 1, 2, 1, 30, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for i, px in enumerate(prices):
        ts = base + timedelta(days=i)
        bars.append(
            Bar(
                symbol=symbol,
                market=mkt,
                period=Period.DAY,
                timestamp=ts,
                open=px,
                high=px * 1.01,
                low=px * 0.99,
                close=px,
                volume=1_000_000,
                raw_volume=10_000,
                turnover=px * 1_000_000,
            )
        )
    return bars


def test_cn_etf_stamp_duty_exempt_and_star50_registered() -> None:
    etf_rule = get_market_rule(Market.CN, "510300.SH")
    star_etf_rule = get_market_rule(Market.CN, "588000.SH")
    stock_rule = get_market_rule(Market.CN, "600519.SH")

    assert etf_rule.sell_stamp_duty_rate == 0.0
    assert star_etf_rule.sell_stamp_duty_rate == 0.0
    assert star_etf_rule.price_limit_pct == 0.20
    assert stock_rule.sell_stamp_duty_rate == 0.0005
    assert "000688.SH" in EXTRA_BROAD_INDICES
    assert "588000.SH" in EXTRA_FLAGSHIP_ETFS
    assert "etf_flow_regime" in STRATEGY_REGISTRY


def test_backtest_engine_partial_target_weight_and_cash_yield() -> None:
    bars = _daily_bars("510300.SH", [4.0, 4.0, 4.0, 4.4, 4.4, 4.4])
    strat = TargetWeightScriptedStrategy(
        name="tiered",
        params={"weights": {0: 0.5, 1: 1.0, 3: 0.5, 4: 0.0}},
    )
    engine = BacktestEngine(
        initial_capital=100_000.0,
        position_pct=1.0,
        slippage_bps=0.0,
        cash_yield_annual=0.02,
    )
    res = engine.run("510300.SH", Period.DAY, bars, strat)

    assert len(res.fills) == 4
    # Bar 1 open: 50% buy (~12,500 shares at 4.0)
    assert res.fills[0].side == SignalSide.BUY
    assert 12_000 <= res.fills[0].quantity <= 12_500
    assert res.fills[0].stamp_duty == 0.0
    # Bar 2 open: scale up from 50% -> 100% (~12,400 additional shares)
    assert res.fills[1].side == SignalSide.BUY
    assert res.fills[1].quantity > 10_000
    # Bar 4 open: trim from 100% -> 50%
    assert res.fills[2].side == SignalSide.SELL
    assert res.fills[2].quantity > 10_000
    # Bar 5 open: exit remaining to 0%
    assert res.fills[3].side == SignalSide.SELL
    assert res.fills[3].quantity > 10_000
    assert res.total_return_pct > 5.0


def test_etf_flow_regime_strategy_dual_engine_and_zero_lookahead() -> None:
    # Build 40 daily bars; price starts flat at 10.0, rises above MA5 on day 25,
    # macro ratio jumps +0.20% on day 22 (pulse -> 50%), resonates with MA5 on day 25 (-> 100%),
    # and plunges -0.20% on day 33 (severe outflow -> 0%).
    start = datetime(2025, 1, 2, 1, 30, tzinfo=timezone.utc)
    prices = [10.0] * 24 + [10.0 + 0.2 * (i - 23) for i in range(24, 40)]
    bars = _daily_bars("510300.SH", prices, start=start)

    ratio_map: dict[str, float] = {}
    for i, b in enumerate(bars):
        d = (b.timestamp + timedelta(hours=8)).strftime("%Y-%m-%d")
        if i < 22:
            ratio_map[d] = 1.00
        elif i < 33:
            ratio_map[d] = 1.25  # +0.25% jump triggers buy_delta_pct=0.15
        else:
            ratio_map[d] = 0.90  # -0.35% drop triggers severe_outflow_pct=-0.15

    strat = create_strategy(
        "etf_flow_regime",
        params={
            "delta_window": 10,
            "buy_delta_pct": 0.15,
            "exit_delta_pct": -0.10,
            "severe_outflow_pct": -0.15,
            "hold_days": 60,
            "trend_ma_period": 5,
            "pulse_weight": 0.5,
        },
    )
    assert isinstance(strat, EtfFlowRegimeStrategy)
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0)
    res = engine.run(
        "510300.SH",
        Period.DAY,
        bars,
        strat,
        record_indicators=True,
        initial_state={"macro_csi300_ratio": ratio_map},
    )

    assert len(res.fills) == 3  # 0->50%, 50->100%, 100->0%
    assert res.fills[0].side == SignalSide.BUY
    assert res.fills[1].side == SignalSide.BUY
    assert res.fills[2].side == SignalSide.SELL
    assert "CSI300_ETF_RATIO_PCT" in res.indicator_series
    assert "SMA_5" in res.indicator_series
    assert res.indicator_panes["SMA_5"] == "main"
    assert res.indicator_panes["CSI300_ETF_RATIO_PCT"] == "sub"

    # Without macro context injected, strategy degrades safely with zero fills
    res_empty = engine.run("510300.SH", Period.DAY, bars, create_strategy("etf_flow_regime"))
    assert res_empty.fills == []


def test_portfolio_backtest_engine_shared_cash_and_rebalance() -> None:
    start = datetime(2025, 1, 2, 1, 30, tzinfo=timezone.utc)
    # Asset A rises steadily; Asset B surges strongly so drift triggers rebalance
    bars_a = _daily_bars("510300.SH", [4.0 + 0.02 * i for i in range(30)], start=start)
    bars_b = _daily_bars("159915.SZ", [2.0 + 0.08 * i for i in range(30)], start=start)

    strat_a = TargetWeightScriptedStrategy(name="test", params={"weights": {0: 1.0, 20: 0.5}})
    strat_b = TargetWeightScriptedStrategy(name="test", params={"weights": {0: 1.0, 20: 0.0}})

    engine = PortfolioBacktestEngine(
        initial_capital=100_000.0,
        slippage_bps=0.0,
        rebalance_days=10,
        cash_yield_annual=0.02,
    )
    port_res = engine.run(
        allocations=[
            PortfolioAllocation(symbol="510300.SH", weight=50.0),
            PortfolioAllocation(symbol="159915.SZ", weight=50.0),
        ],
        period=Period.DAY,
        bars_by_symbol={"510300.SH": bars_a, "159915.SZ": bars_b},
        strategies_by_symbol={"510300.SH": strat_a, "159915.SZ": strat_b},
        strategy_label="test",
    )

    assert port_res.backtest.final_equity > 100_000.0
    assert port_res.backtest.bars_count == 30
    assert len(port_res.asset_summaries) == 2
    by_sym = {a.symbol: a for a in port_res.asset_summaries}
    assert abs(by_sym["510300.SH"].allocation_weight - 0.5) < 1e-6
    assert abs(by_sym["159915.SZ"].allocation_weight - 0.5) < 1e-6
    # After bar 20: A target = 50% * 0.5 = 25%, B target = 50% * 0.0 = 0%
    assert abs(by_sym["510300.SH"].latest_target_portfolio_pct - 25.0) < 1e-6
    assert abs(by_sym["159915.SZ"].latest_target_portfolio_pct - 0.0) < 1e-6
    assert by_sym["159915.SZ"].final_quantity == 0
    assert port_res.final_cash_pct > 70.0


def test_web_api_portfolio_and_etf_flow_backtest(tmp_path: Path) -> None:
    from cairn.core.models import TradeSessionFilter
    from cairn.data.quota import StateDatabase
    from cairn.data.storage import MarketDataStore
    from cairn.data.tushare import tushare_daily_to_bars

    cfg = CairnSettings(cairn_data_dir=tmp_path / "data", cairn_reports_dir=tmp_path / "reports")
    cfg.ensure_dirs()
    state_db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, state_db)
    macro = MacroDataStore(cfg.cairn_data_dir, market_store=store)

    # Seed synthetic 40-day K-lines into unified MarketDataStore + non-K-line metadata into MacroDataStore
    start = datetime(2025, 1, 2, tzinfo=timezone.utc)
    idx_basic_rows: list[dict[str, Any]] = []
    idx_daily_rows: list[dict[str, Any]] = []
    f510_daily: list[dict[str, Any]] = []
    f510_nav: list[dict[str, Any]] = []
    f510_share: list[dict[str, Any]] = []
    f159_daily: list[dict[str, Any]] = []
    f159_nav: list[dict[str, Any]] = []

    for i in range(40):
        d8 = (start + timedelta(days=i)).strftime("%Y%m%d")
        # Ratio jumps from 1.0% -> 1.3% on day 22
        sh_wan = 1_000_000.0 if i < 22 else 1_300_000.0
        px300 = 4.0 if i < 22 else 4.0 + 0.05 * (i - 21)
        pxcyb = 2.0 if i < 22 else 2.0 + 0.06 * (i - 21)
        idx_basic_rows.append({"ts_code": "000300.SH", "trade_date": d8, "float_mv": 40_000_000_000_000.0, "total_mv": 50_000_000_000_000.0, "pe_ttm": 13.0, "pb": 1.4})
        idx_daily_rows.append({"ts_code": "000300.SH", "trade_date": d8, "open": 4000.0, "high": 4050.0, "low": 3980.0, "close": 4000.0 + i * 5.0, "vol": 1e6, "amount": 1e8})
        f510_daily.append({"ts_code": "510300.SH", "trade_date": d8, "open": px300, "high": px300 * 1.01, "low": px300 * 0.99, "close": px300, "vol": 100_000.0, "amount": px300 * 1000.0})
        f510_nav.append({"ts_code": "510300.SH", "nav_date": d8, "unit_nav": px300, "adj_nav": px300})
        f510_share.append({"ts_code": "510300.SH", "trade_date": d8, "fd_share": sh_wan})
        f159_daily.append({"ts_code": "159915.SZ", "trade_date": d8, "open": pxcyb, "high": pxcyb * 1.01, "low": pxcyb * 0.99, "close": pxcyb, "vol": 100_000.0, "amount": pxcyb * 1000.0})
        f159_nav.append({"ts_code": "159915.SZ", "nav_date": d8, "unit_nav": pxcyb, "adj_nav": pxcyb})

    store.save_bars(tushare_daily_to_bars("000300.SH", Market.CN, idx_daily_rows, is_cn_lot_vol=True), session=TradeSessionFilter.INTRADAY)
    store.save_bars(tushare_daily_to_bars("510300.SH", Market.CN, f510_daily, is_cn_lot_vol=True), session=TradeSessionFilter.INTRADAY)
    store.save_bars(tushare_daily_to_bars("159915.SZ", Market.CN, f159_daily, is_cn_lot_vol=True), session=TradeSessionFilter.INTRADAY)
    macro.upsert_rows("index_dailybasic", "000300.SH", idx_basic_rows, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("fund_nav", "510300.SH", f510_nav, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")
    macro.upsert_rows("fund_share", "510300.SH", f510_share, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("fund_nav", "159915.SZ", f159_nav, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")

    app = create_app(settings=cfg, state_db=state_db, store=store)
    client = TestClient(app)

    # 1. Single-symbol macro strategy backtest
    r1 = client.post(
        "/api/backtest/run",
        json={
            "symbol": "510300.SH",
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "params": {"delta_window": 10, "buy_delta_pct": 0.15, "trend_ma_period": 5, "pulse_weight": 0.5},
            "auto_sync": False,
        },
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["summary"]["total_trades"] >= 1
    assert "CSI300_ETF_RATIO_PCT" in d1["indicators"]

    # 2. Multi-asset portfolio backtest (50% 510300 + 50% 159915)
    r2 = client.post(
        "/api/backtest/portfolio",
        json={
            "allocations": [
                {"symbol": "510300.SH", "weight": 50},
                {"symbol": "159915.SZ", "weight": 50},
            ],
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "params": {"delta_window": 10, "buy_delta_pct": 0.15, "trend_ma_period": 5, "pulse_weight": 0.5},
            "rebalance_days": 20,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert len(d2["portfolio"]["assets"]) == 2
    assert d2["summary"]["total_trades"] >= 2
    assert all("symbol" in f for f in d2["fills"])
    assert "510300.SH" in d2["portfolio"]["bars_by_symbol"]
    assert "159915.SZ" in d2["portfolio"]["bars_by_symbol"]
    assert "510300.SH" in d2["portfolio"]["indicators_by_symbol"]

    # 3. Single-asset parity: /backtest/run, /backtest/portfolio (rebalance=0), /backtest/batch,
    #    /backtest/compare-strategies, and /backtest/grid must produce identical returns under matching params.
    shared_strat_params = {
        "delta_window": 10,
        "buy_delta_pct": 0.15,
        "trend_ma_period": 5,
        "pulse_weight": 0.5,
    }
    r_single = client.post(
        "/api/backtest/run",
        json={
            "symbol": "510300.SH",
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "params": shared_strat_params,
            "capital": 100000,
            "position_pct": 0.9,
            "slippage_bps": 2.0,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r_single.status_code == 200, r_single.text
    s_sum = r_single.json()["summary"]
    assert s_sum["position_pct"] == 0.9
    assert s_sum["cash_yield_annual"] == 0.02

    r_port_1 = client.post(
        "/api/backtest/portfolio",
        json={
            "allocations": [{"symbol": "510300.SH", "weight": 50}],
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "params": shared_strat_params,
            "rebalance_days": 0,
            "rebalance_drift_threshold": 0.03,
            "capital": 100000,
            "position_pct": 0.9,
            "slippage_bps": 2.0,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r_port_1.status_code == 200, r_port_1.text
    p_data = r_port_1.json()
    assert p_data["summary"]["total_return_pct"] == s_sum["total_return_pct"]
    assert p_data["summary"]["final_equity"] == s_sum["final_equity"]
    assert p_data["summary"]["total_trades"] == s_sum["total_trades"]
    assert p_data["portfolio"]["position_pct"] == 0.9
    assert p_data["portfolio"]["rebalance_drift_threshold"] == 0.03

    r_grid_1 = client.post(
        "/api/backtest/grid",
        json={
            "symbol": "510300.SH",
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "base_params": shared_strat_params,
            "x_param": "delta_window",
            "x_values": [10],
            "capital": 100000,
            "position_pct": 0.9,
            "slippage_bps": 2.0,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r_grid_1.status_code == 200, r_grid_1.text
    g_best = r_grid_1.json()["best"]
    assert g_best["total_return_pct"] == s_sum["total_return_pct"]
    assert g_best["final_equity"] == s_sum["final_equity"]

    r_batch_1 = client.post(
        "/api/backtest/batch",
        json={
            "symbols": ["510300.SH"],
            "period": "day",
            "strategy_type": "etf_flow_regime",
            "params": shared_strat_params,
            "capital": 100000,
            "position_pct": 0.9,
            "slippage_bps": 2.0,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r_batch_1.status_code == 200, r_batch_1.text
    assert r_batch_1.json()["best"]["final_equity"] == s_sum["final_equity"]

    r_cmp_1 = client.post(
        "/api/backtest/compare-strategies",
        json={
            "symbol": "510300.SH",
            "period": "day",
            "strategy_types": ["etf_flow_regime"],
            "params_by_strategy": {"etf_flow_regime": shared_strat_params},
            "capital": 100000,
            "position_pct": 0.9,
            "slippage_bps": 2.0,
            "cash_yield_annual": 0.02,
            "auto_sync": False,
        },
    )
    assert r_cmp_1.status_code == 200, r_cmp_1.text
    assert r_cmp_1.json()["best"]["final_equity"] == s_sum["final_equity"]


def test_macro_all_weather_strategy_scoring_and_web_api(tmp_path: Path) -> None:
    assert "macro_all_weather" in STRATEGY_REGISTRY
    start = datetime(2025, 1, 2, 1, 30, tzinfo=timezone.utc)
    bars = _daily_bars("510300.SH", [10.0] * 10 + [10.0 + 0.1 * i for i in range(25)], start=start)
    bundle = {
        "erp_by_date": {"2025-01-02": 5.6, "2025-01-25": 4.2},
        "m1_accel_by_date": {"2025-01-02": 0.5},
        "credit_impulse_by_date": {"2025-01-02": -0.3, "2025-01-18": 1.2},
        "csi300_ratio_by_date": {
            (b.timestamp + timedelta(hours=8)).strftime("%Y-%m-%d"): 1.0 for b in bars
        },
    }
    strat = create_strategy("macro_all_weather", params={"trend_ma_period": 5, "erp_threshold": 5.0})
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0)
    res = engine.run(
        "510300.SH",
        Period.DAY,
        bars,
        strat,
        record_indicators=True,
        initial_state={"macro_all_weather": bundle},
    )
    assert len(res.fills) >= 2
    assert "ERP_PCT" in res.indicator_series
    assert "M1_ACCEL_3M" in res.indicator_series
    assert "CREDIT_IMPULSE" in res.indicator_series
    assert "SMA_5" in res.indicator_series
    assert res.indicator_panes["SMA_5"] == "main"
    assert res.indicator_panes["ERP_PCT"] == "sub"

    # Also verify MacroDataStore.get_macro_all_weather_bundle() + /api/backtest/portfolio
    from cairn.core.models import TradeSessionFilter
    from cairn.data.quota import StateDatabase
    from cairn.data.storage import MarketDataStore
    from cairn.data.tushare import tushare_daily_to_bars

    cfg = CairnSettings(cairn_data_dir=tmp_path / "data", cairn_reports_dir=tmp_path / "reports")
    cfg.ensure_dirs()
    state_db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, state_db)
    macro = MacroDataStore(cfg.cairn_data_dir, market_store=store)
    # Seed 30 months of CN_M and SF_MONTH + 40 days of CN10Y / 000300 / 510300
    cn_m_rows = []
    sf_rows = []
    for k in range(30):
        y = 2022 + (k // 12)
        m = (k % 12) + 1
        ym = f"{y:04d}{m:02d}"
        cn_m_rows.append({"month": ym, "m1_yoy": 2.0 + 0.2 * k, "m2_yoy": 8.0})
        sf_rows.append({"month": ym, "inc_month": 20000.0 + 500.0 * k})
    macro.upsert_rows("macro", "CN_M", cn_m_rows, unique_cols=["month"], sort_col="month")
    macro.upsert_rows("macro", "SF_MONTH", sf_rows, unique_cols=["month"], sort_col="month")

    cn10y_rows, idx_b, f_d, f_n = [], [], [], []
    base_d = datetime(2025, 1, 2, tzinfo=timezone.utc)
    for i in range(40):
        d8 = (base_d + timedelta(days=i)).strftime("%Y%m%d")
        px = 4.0 + 0.02 * i
        cn10y_rows.append({"trade_date": d8, "curve_term": "10.0000", "yield": "1.65"})
        idx_b.append({"ts_code": "000300.SH", "trade_date": d8, "float_mv": 4e13, "total_mv": 5e13, "pe_ttm": 13.0, "pb": 1.3})
        f_d.append({"ts_code": "510300.SH", "trade_date": d8, "open": px, "high": px * 1.01, "low": px * 0.99, "close": px, "vol": 1e5, "amount": 4e5})
        f_n.append({"ts_code": "510300.SH", "nav_date": d8, "unit_nav": px, "adj_nav": px})
    store.save_bars(tushare_daily_to_bars("510300.SH", Market.CN, f_d, is_cn_lot_vol=True), session=TradeSessionFilter.INTRADAY)
    macro.upsert_rows("macro", "CN10Y", cn10y_rows, unique_cols=["trade_date"])
    macro.upsert_rows("index_dailybasic", "000300.SH", idx_b, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("fund_nav", "510300.SH", f_n, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")

    built = macro.get_macro_all_weather_bundle()
    assert len(built["erp_by_date"]) == 40
    assert len(built["m1_accel_by_date"]) > 0
    assert len(built["credit_impulse_by_date"]) > 0

    app = create_app(settings=cfg, state_db=state_db, store=store)
    client = TestClient(app)
    r = client.post(
        "/api/backtest/portfolio",
        json={
            "allocations": [{"symbol": "510300.SH", "weight": 100}],
            "period": "day",
            "strategy_type": "macro_all_weather",
            "params": {"trend_ma_period": 5},
            "auto_sync": False,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["total_trades"] >= 1

