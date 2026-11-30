"""Unit tests for the lightweight Polars-native Factor Lab and Quant Firewall."""

from __future__ import annotations

import math

import polars as pl

from cairn.research.factor_lab import (
    FactorFirewall,
    FactorFirewallConfig,
    SplitConfig,
    cs_rank,
    cs_zscore,
    evaluate_cross_sectional_factor,
    evaluate_timing_factor,
)


def _make_synthetic_panel() -> pl.DataFrame:
    """Create a 3-era synthetic cross-sectional dataset with known predictive signal."""
    rows: list[dict[str, object]] = []
    dates: list[str] = []
    for yr in (2020, 2021, 2022, 2023, 2024, 2025):
        for m in range(1, 13):
            for d in range(1, 21):
                dates.append(f"{yr}{m:02d}{d:02d}")

    symbols = [f"SW_{i:02d}" for i in range(20)]
    for d_idx, dt in enumerate(dates):
        for s_idx, sym in enumerate(symbols):
            # Deterministic signal + mild noise
            base = math.sin(d_idx * 0.13 + s_idx * 0.7)
            alt = math.cos(d_idx * 0.19 - s_idx * 1.1)
            # True forward return responds strongly to `base`, weakly to `alt`
            fwd = 0.015 * base + 0.006 * alt + 0.004 * math.sin(d_idx * 1.7 + s_idx * 2.3)
            # Overfit factor: works in 2020-2021, flips sign in 2022-2025
            overfit = base if dt < "20220101" else -base
            rows.append(
                {
                    "trade_date": dt,
                    "symbol": sym,
                    "good_alpha": base,
                    "redundant_alpha": base * 2.0 + 0.05 * alt,
                    "ortho_alpha": alt,
                    "overfit_alpha": overfit,
                    "inverse_alpha": -base,
                    "fwd_ret_20d": fwd,
                }
            )
    return pl.DataFrame(rows)


def test_cross_sectional_evaluator_and_firewall() -> None:
    panel = _make_synthetic_panel()
    splits = SplitConfig(
        train_start="20200101",
        train_end="20211231",
        valid_start="20220101",
        valid_end="20231231",
        test_start="20240101",
        test_end="20251231",
    )
    fw = FactorFirewall(FactorFirewallConfig(max_pairwise_corr=0.75))

    # 1. Good alpha passes all splits
    r_good = evaluate_cross_sectional_factor(
        panel,
        name="good_alpha",
        hypothesis="True synthetic alpha",
        factor_col="good_alpha",
        fwd_ret_col="fwd_ret_20d",
        horizon=5,
        rebalance_freq=5,
        top_k=4,
        split_cfg=splits,
    )
    assert r_good.direction == 1
    assert r_good.splits["train"].mean_rank_ic > 0.5
    assert r_good.splits["valid"].mean_rank_ic > 0.5
    assert r_good.splits["test"].mean_rank_ic > 0.5
    assert r_good.splits["test"].monotonicity == 1.0
    assert fw.submit(r_good, panel.select("trade_date", "symbol", pl.col("good_alpha").alias("factor_val")))

    # 2. Redundant alpha (corr ~ 0.99 with good_alpha) is rejected by deduplication
    r_red = evaluate_cross_sectional_factor(
        panel,
        name="redundant_alpha",
        hypothesis="Scaled copy of good_alpha",
        factor_col="redundant_alpha",
        fwd_ret_col="fwd_ret_20d",
        horizon=5,
        rebalance_freq=5,
        top_k=4,
        split_cfg=splits,
    )
    assert not fw.submit(r_red, panel.select("trade_date", "symbol", pl.col("redundant_alpha").alias("factor_val")))
    assert r_red.max_corr_with_library > 0.95
    assert any("redundant_with_good_alpha" in n for n in r_red.firewall_notes)

    # 3. Orthogonal alpha passes alongside good_alpha
    r_ortho = evaluate_cross_sectional_factor(
        panel,
        name="ortho_alpha",
        hypothesis="Independent orthogonal signal",
        factor_col="ortho_alpha",
        fwd_ret_col="fwd_ret_20d",
        horizon=5,
        rebalance_freq=5,
        top_k=4,
        split_cfg=splits,
    )
    assert fw.submit(r_ortho, panel.select("trade_date", "symbol", pl.col("ortho_alpha").alias("factor_val")))
    assert len(fw.accepted) == 2

    # 4. Overfit alpha fails OOS sign consistency check
    r_overfit = evaluate_cross_sectional_factor(
        panel,
        name="overfit_alpha",
        hypothesis="Flips out-of-sample",
        factor_col="overfit_alpha",
        fwd_ret_col="fwd_ret_20d",
        horizon=5,
        rebalance_freq=5,
        top_k=4,
        split_cfg=splits,
    )
    assert not fw.submit(r_overfit, panel.select("trade_date", "symbol", pl.col("overfit_alpha").alias("factor_val")))
    assert any("oos_sign_flip" in n for n in r_overfit.firewall_notes)

    # 5. Inverse alpha auto-orients direction = -1 from Train only
    r_inv = evaluate_cross_sectional_factor(
        panel,
        name="inverse_alpha",
        hypothesis="Inverted true alpha",
        factor_col="inverse_alpha",
        fwd_ret_col="fwd_ret_20d",
        horizon=5,
        rebalance_freq=5,
        top_k=4,
        split_cfg=splits,
    )
    assert r_inv.direction == -1
    assert r_inv.splits["test"].mean_rank_ic > 0.5


def test_polars_cs_operators_and_timing_evaluator() -> None:
    df = pl.DataFrame(
        {
            "trade_date": ["20240102"] * 5,
            "symbol": ["A", "B", "C", "D", "E"],
            "x": [1.0, 2.0, 3.0, 4.0, 100.0],
        }
    ).with_columns(
        cs_rank(pl.col("x")).alias("r"),
        cs_zscore(pl.col("x")).alias("z"),
    )
    assert df["r"].to_list() == [-0.5, -0.25, 0.0, 0.25, 0.5]
    # Winsorized z-score should keep outlier bounded
    assert max(abs(v) for v in df["z"].to_list()) <= 3.0

    # Timing evaluator test
    t_rows = []
    for i in range(600):
        yr = 2020 + i // 100
        m = (i % 100) // 10 + 1
        d = (i % 10) + 1
        sig = math.sin(i * 0.07)
        r1 = 0.008 * sig + 0.002 * math.cos(i * 0.31)
        t_rows.append(
            {
                "trade_date": f"{yr}{m:02d}{d:02d}",
                "macro_sig": sig,
                "next_ret_1d": r1,
                "fwd_ret_20d": 0.05 * sig,
            }
        )
    t_df = pl.DataFrame(t_rows)
    t_rep = evaluate_timing_factor(
        t_df,
        name="macro_sig",
        hypothesis="Synthetic regime indicator",
        factor_col="macro_sig",
        min_warmup=30,
        split_cfg=SplitConfig("20200101", "20211231", "20220101", "20231231", "20240101", "20251231"),
    )
    assert t_rep.passed_firewall
    assert t_rep.splits["test"].strategy_sharpe > t_rep.splits["test"].benchmark_sharpe


def test_etf_adjusted_day_bars_guards_bond_nav_scale_glitch(tmp_path) -> None:
    """Verify load_etf_adjusted_day_bars ignores 100x unit-scale glitches in Tushare fund_nav (e.g. 511010.SH)."""
    from datetime import datetime, timedelta, timezone
    from cairn.data.tushare import MacroDataStore

    macro = MacroDataStore(tmp_path / "data")
    start = datetime(2026, 5, 25, tzinfo=timezone.utc)
    daily_rows, nav_rows = [], []
    for i in range(12):
        d8 = (start + timedelta(days=i)).strftime("%Y%m%d")
        px = 141.0 + 0.05 * i
        daily_rows.append({"ts_code": "511010.SH", "trade_date": d8, "open": px, "high": px + 0.1, "low": px - 0.1, "close": px, "vol": 10000.0, "amount": px * 1000.0})
        # Inject Tushare-like 100x par-value scale glitch on day 8 (141 -> 1.45)
        adj_n = (141.5 + 0.05 * i) if i < 8 else (1.45 + 0.001 * i)
        nav_rows.append({"ts_code": "511010.SH", "nav_date": d8, "unit_nav": px, "adj_nav": adj_n})

    macro.upsert_rows("fund_daily", "511010.SH", daily_rows, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("fund_nav", "511010.SH", nav_rows, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")

    bars = macro.load_etf_adjusted_day_bars("511010.SH", forward_adjust=True)
    assert len(bars) == 12
    for i in range(1, len(bars)):
        ret = bars[i].close / bars[i - 1].close - 1.0
        assert abs(ret) < 0.02, f"Unexpected jump {ret:.4f} on bar {i}"


def test_unified_kline_source_and_fund_nav_corp_actions(tmp_path) -> None:
    """Verify MarketDataStore is the single K-line source of truth and fund_nav derives corp_actions cleanly."""
    from datetime import datetime, timedelta, timezone
    from cairn.core.models import AdjustMode, Bar, Market, Period, TradeSessionFilter
    from cairn.data.quota import StateDatabase
    from cairn.data.storage import MarketDataStore
    from cairn.data.tushare import MacroDataStore, fund_nav_to_corp_actions

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    state_db = StateDatabase(data_dir / "cairn_state.sqlite")
    store = MarketDataStore(data_dir, state_db)
    macro = MacroDataStore(data_dir, market_store=store)

    # Seed 5 unified daily bars in MarketDataStore (Nov 25..Nov 30), with an ETF cash dividend on Nov 27
    base = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)  # 2026-11-25 00:00 CST
    etf_bars = [
        Bar(
            symbol="510300.SH",
            market=Market.CN,
            period=Period.DAY,
            timestamp=base + timedelta(days=i),
            open=4.00 if i < 2 else 3.92,
            high=4.05 if i < 2 else 3.98,
            low=3.95 if i < 2 else 3.88,
            close=4.00 if i < 2 else 3.92,
            volume=100000,
            raw_volume=1000,
            turnover=400000.0,
            session="Intraday",
        )
        for i in range(6)
    ]
    store.save_bars(etf_bars, session=TradeSessionFilter.INTRADAY)

    # Seed stale legacy macro/fund_daily stopping early at Nov 27 + fund_nav with 2% dividend jump on Nov 27
    macro.upsert_rows(
        "fund_daily",
        "510300.SH",
        [{"ts_code": "510300.SH", "trade_date": "20261125", "open": 4.0, "high": 4.05, "low": 3.95, "close": 4.0, "vol": 1000.0, "amount": 400.0}],
        unique_cols=["ts_code", "trade_date"],
    )
    nav_rows = [
        {"ts_code": "510300.SH", "nav_date": "20261125", "unit_nav": 4.00, "adj_nav": 4.00},
        {"ts_code": "510300.SH", "nav_date": "20261126", "unit_nav": 4.00, "adj_nav": 4.00},
        {"ts_code": "510300.SH", "nav_date": "20261127", "unit_nav": 3.92, "adj_nav": 4.00},  # ~2% dividend
        {"ts_code": "510300.SH", "nav_date": "20261130", "unit_nav": 3.92, "adj_nav": 4.00},
    ]
    macro.upsert_rows("fund_nav", "510300.SH", nav_rows, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")

    # 1) Sync fund_nav -> corp_actions
    synced = macro.sync_etf_corp_actions_from_nav(state_db, store)
    assert synced["510300.SH"] == 1
    acts = state_db.get_corp_actions("510300.SH")
    assert len(acts) == 1 and acts[0].ex_date == "2026-11-27" and acts[0].cash_dividend > 0.07

    # 2) Unified MarketDataStore forward-adjusted load returns ALL 6 bars (never truncated by stale legacy macro)
    #    and eliminates the ex-dividend cliff smoothly
    fwd_bars = store.load_bars("510300.SH", Period.DAY, None, None, TradeSessionFilter.INTRADAY, AdjustMode.FORWARD)
    assert len(fwd_bars) == 6
    assert abs(fwd_bars[1].close - fwd_bars[2].close) < 0.01

    # 3) MacroDataStore.load_etf_adjusted_day_bars delegates to unified MarketDataStore (all 6 bars, not stale 1 bar)
    via_macro = macro.load_etf_adjusted_day_bars("510300.SH", forward_adjust=True)
    assert len(via_macro) == 6
    assert abs(via_macro[1].close - via_macro[2].close) < 0.01

    # 4) Unit-scale glitch (100x bond par) is ignored by fund_nav_to_corp_actions
    glitch_actions = fund_nav_to_corp_actions(
        "511010.SH",
        [
            {"nav_date": "20260525", "unit_nav": 141.0, "adj_nav": 141.5},
            {"nav_date": "20260526", "unit_nav": 141.1, "adj_nav": 1.45},
        ],
        {"20260525": 141.0, "20260526": 141.1},
    )
    assert glitch_actions == []


def test_five_pillar_macro_all_weather_with_cpi_ppi_scissors(tmp_path) -> None:
    """Verify CPI-PPI 5th pillar PIT lag, 5-vote weighting (20% each), and graceful 4-pillar fallback."""
    from datetime import datetime, timedelta, timezone
    from cairn.backtest.engine import BacktestEngine
    from cairn.core.models import Bar, Market, Period
    from cairn.data.tushare import MacroDataStore
    from cairn.strategy import create_strategy

    macro = MacroDataStore(tmp_path / "data")
    cpi_rows = [{"month": "202501", "nt_yoy": 1.2}, {"month": "202502", "nt_yoy": 0.5}]
    ppi_rows = [{"month": "202501", "ppi_yoy": -1.0}, {"month": "202502", "ppi_yoy": 1.5}]
    macro.upsert_rows("macro", "CN_CPI", cpi_rows, unique_cols=["month"], sort_col="month")
    macro.upsert_rows("macro", "CN_PPI", ppi_rows, unique_cols=["month"], sort_col="month")
    built = macro.get_macro_all_weather_bundle()
    # Strictly lagged to next month 15th: 202501 -> 2025-02-15 (+2.2), 202502 -> 2025-03-15 (-1.0)
    assert built["cpi_ppi_scissors_by_date"]["2025-02-15"] == 2.2
    assert built["cpi_ppi_scissors_by_date"]["2025-03-15"] == -1.0

    # Test 5-pillar scoring (40% -> 60% when CPI-PPI turns positive on 2025-02-15)
    start = datetime(2025, 2, 1, 1, 30, tzinfo=timezone.utc)
    bars = [
        Bar(
            symbol="510300.SH",
            market=Market.CN,
            period=Period.DAY,
            timestamp=start + timedelta(days=i),
            open=4.0,
            high=4.05,
            low=3.95,
            close=4.0,
            volume=1_000_000,
            raw_volume=10_000,
            turnover=4_000_000.0,
        )
        for i in range(30)
    ]
    bundle = {
        "erp_by_date": {"2025-02-01": 6.0},
        "m1_accel_by_date": {"2025-02-01": 0.5},
        "credit_impulse_by_date": {"2025-02-01": -0.5},
        "csi300_ratio_by_date": {"2025-02-01": 1.0},
        "cpi_ppi_scissors_by_date": {"2025-02-01": -0.5, "2025-02-15": 1.8},
    }
    strat5 = create_strategy("macro_all_weather", params={"trend_ma_period": 5, "use_scissors_pillar": 1})
    res5 = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0).run(
        "510300.SH", Period.DAY, bars, strat5, record_indicators=True, initial_state={"macro_all_weather": bundle}
    )
    assert "CPI_PPI_SCISSORS" in res5.indicator_series
    # Initial 2/5=40%, then 3/5=60% on 2025-02-15 -> 2 BUY fills
    tw_vals = [v for _, v in res5.indicator_series["TARGET_WEIGHT_PCT"]]
    assert 40.0 in tw_vals and 60.0 in tw_vals

    # When use_scissors_pillar=0, falls back to 4-pillar (2/4=50%)
    strat4 = create_strategy("macro_all_weather", params={"trend_ma_period": 5, "use_scissors_pillar": 0})
    res4 = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0).run(
        "510300.SH", Period.DAY, bars, strat4, record_indicators=True, initial_state={"macro_all_weather": bundle}
    )
    tw_vals4 = [v for _, v in res4.indicator_series["TARGET_WEIGHT_PCT"]]
    assert 50.0 in tw_vals4 and 60.0 not in tw_vals4


def test_cross_asset_rotation_dynamic_portfolio_and_safe_haven() -> None:
    """Verify CrossAssetEtfRotationStrategy concentrates into top-K leaders and rotates to 511010.SH on downtrend."""
    from datetime import datetime, timedelta, timezone
    from cairn.backtest.portfolio import PortfolioAllocation, PortfolioBacktestEngine
    from cairn.core.models import Bar, Market, Period
    from cairn.strategy import STRATEGY_REGISTRY, create_strategy

    assert "cross_asset_rotation" in STRATEGY_REGISTRY
    start = datetime(2025, 1, 2, 1, 30, tzinfo=timezone.utc)

    def _mk_bars(sym: str, prices: list[float]) -> list[Bar]:
        return [
            Bar(
                symbol=sym,
                market=Market.CN,
                period=Period.DAY,
                timestamp=start + timedelta(days=i),
                open=p,
                high=p * 1.005,
                low=p * 0.995,
                close=p,
                volume=1_000_000,
                raw_volume=10_000,
                turnover=p * 1_000_000,
            )
            for i, p in enumerate(prices)
        ]

    n = 90
    # Leader A rises smoothly first 60 days then crashes; B falls steadily; Bond 511010 creeps up safely
    px_a = [2.0 * (1.004 ** i) if i < 60 else 2.0 * (1.004 ** 59) * (0.985 ** (i - 59)) for i in range(n)]
    px_b = [3.0 * (0.996 ** i) for i in range(n)]
    px_bond = [100.0 * (1.0002 ** i) for i in range(n)]

    bars_map = {"513100.SH": _mk_bars("513100.SH", px_a), "510300.SH": _mk_bars("510300.SH", px_b), "511010.SH": _mk_bars("511010.SH", px_bond)}
    params = {"slope_window": 20, "top_k": 1, "rebalance_days": 5, "trend_ma_period": 20, "inv_vol_weight": 0}
    strats = {sym: create_strategy("cross_asset_rotation", params=params) for sym in bars_map}

    engine = PortfolioBacktestEngine(initial_capital=100_000.0, slippage_bps=0.0, rebalance_days=0)
    res = engine.run(
        allocations=[PortfolioAllocation(symbol=s, weight=1.0) for s in bars_map],
        period=Period.DAY,
        bars_by_symbol=bars_map,
        strategies_by_symbol=strats,
        strategy_label="cross_asset_rotation",
        record_indicators=True,
    )
    by_sym = {a.symbol: a for a in res.asset_summaries}
    # Dynamic allocation allows concentrating 100% into a single asset (exceeding static 33.3% weight)
    assert res.backtest.total_trades >= 2
    # At the end (after A crashed & B fell), 100% target weight should have rotated into safe haven 511010.SH
    assert by_sym["511010.SH"].latest_target_portfolio_pct == 100.0
    assert by_sym["513100.SH"].latest_target_portfolio_pct == 0.0
    assert by_sym["510300.SH"].latest_target_portfolio_pct == 0.0
    assert res.backtest.final_equity > 105_000.0


def test_rotation_scoring_services_offline(tmp_path) -> None:
    """Verify Shenwan L1 sector scoring and Cross-Asset ETF scoring on synthetic offline Parquet archives."""
    from datetime import datetime, timedelta, timezone
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_cross_asset_etfs, score_shenwan_l1_sectors

    macro = MacroDataStore(tmp_path / "data")
    start = datetime(2024, 1, 2, tzinfo=timezone.utc)

    # Seed 6 synthetic Shenwan L1 sectors with 260 trading days
    cls_rows = []
    for s_idx in range(6):
        code = f"8010{s_idx + 1}0.SI"
        cls_rows.append({"index_code": code, "industry_name": f"测试行业{s_idx + 1}", "level": "L1", "src": "SW2021"})
        sw_rows = []
        # Sector 0: strong uptrend + flat PE (high EPS growth) + calm amount -> should rank #1
        # Sector 5: flat/weak price + huge late amount spike (crowded) -> should rank last
        for d_i in range(260):
            d8 = (start + timedelta(days=d_i)).strftime("%Y%m%d")
            drift = 0.0022 if s_idx == 0 else (-0.001 if s_idx == 5 else 0.0003 * (3 - s_idx))
            c = 1000.0 * ((1.0 + drift) ** d_i)
            amt = 1e9 * (6.0 if (s_idx == 5 and d_i > 240) else 1.0)
            sw_rows.append({"ts_code": code, "trade_date": d8, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "vol": 1e6, "amount": amt, "pe": 15.0, "pb": 1.8, "float_mv": 1e11})
        macro.upsert_rows("sw_daily", code, sw_rows, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("meta", "sw_l1_classify", cls_rows, unique_cols=["index_code"], sort_col="index_code")

    sec_snap = score_shenwan_l1_sectors(macro, top_n=2)
    assert sec_snap.total_sectors == 6
    assert sec_snap.top_sectors[0].symbol == "801010.SI"
    assert sec_snap.top_sectors[0].name == "测试行业1"
    assert sec_snap.bottom_sectors[0].symbol == "801060.SI"

    # Seed 3 synthetic cross-asset ETFs for offline ETF scoring
    for sym, drift in [("513100.SH", 0.0025), ("510300.SH", -0.001), ("511010.SH", 0.0002)]:
        fd_rows, fn_rows = [], []
        for d_i in range(80):
            d8 = (start + timedelta(days=d_i)).strftime("%Y%m%d")
            c = 2.0 * ((1.0 + drift) ** d_i)
            fd_rows.append({"ts_code": sym, "trade_date": d8, "open": c, "high": c * 1.005, "low": c * 0.995, "close": c, "vol": 1e5, "amount": c * 1e5})
            fn_rows.append({"ts_code": sym, "nav_date": d8, "unit_nav": c, "adj_nav": c})
        macro.upsert_rows("fund_daily", sym, fd_rows, unique_cols=["ts_code", "trade_date"])
        macro.upsert_rows("fund_nav", sym, fn_rows, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")

    etf_snap = score_cross_asset_etfs(
        macro,
        symbols=[("513100.SH", "纳指ETF"), ("510300.SH", "沪深300ETF"), ("511010.SH", "国债ETF")],
        top_k=1,
    )
    assert etf_snap.rows[0].symbol == "513100.SH"
    assert etf_snap.target_allocations == {"513100.SH": 100.0}

