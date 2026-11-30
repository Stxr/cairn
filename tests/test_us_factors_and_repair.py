"""Offline unit tests for US/HK split-splice repair, US macro bundle, and US factor services."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from cairn.core.models import AdjustMode, Bar, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import (
    MacroDataStore,
    reconcile_split_and_splice_bars,
    unadjust_bars_with_splits,
)


def _mk_us_bars(symbol: str, pairs: list[tuple[str, float, int]]) -> list[Bar]:
    bars: list[Bar] = []
    for d_iso, close, vol in pairs:
        dt = datetime.fromisoformat(f"{d_iso}T05:00:00+00:00")
        bars.append(
            Bar(
                symbol=symbol,
                market=Market.US,
                period=Period.DAY,
                timestamp=dt,
                open=close,
                high=close * 1.01,
                low=close * 0.99,
                close=close,
                volume=vol,
                raw_volume=vol,
                turnover=close * vol,
                session="normal",
            )
        )
    return bars


def test_reconcile_split_and_splice_bars_handles_splice_and_multi_splits(tmp_path: Path) -> None:
    """Verify splice boundary + multi-split + Tushare partial-batch quirk + true biotech jump."""
    # Synthetic NVDA-like case:
    # - 2022-11-30 & 2022-12-01: pre-splice Tushare split-adjusted ($17.0, $17.1)
    # - 2022-12-02: splice jump to Longbridge NoAdjust ($170.0, 10x scale)
    # - 2024-06-07: Longbridge NoAdjust pre-split ($1200.0)
    # - 2024-06-10: Longbridge NoAdjust post 10:1 split ($121.0)
    local = _mk_us_bars(
        "NVDA.US",
        [
            ("2022-11-30", 17.0, 50_000_000),
            ("2022-12-01", 17.1, 50_000_000),
            ("2022-12-02", 169.0, 5_000_000),
            ("2024-06-07", 1200.0, 40_000_000),
            ("2024-06-10", 121.0, 400_000_000),
        ],
    )
    ts_daily = [
        {"trade_date": "20221130", "close": 17.0},
        {"trade_date": "20221201", "close": 17.1},
        {"trade_date": "20221202", "close": 16.9},
        {"trade_date": "20240607", "close": 120.0},
        {"trade_date": "20240610", "close": 121.0},
    ]

    repaired, actions, summary = reconcile_split_and_splice_bars("NVDA.US", Market.US, local, ts_daily)
    assert summary["splice_fixes"] == [("2022-12-02", 10.0)]
    assert summary["splits"] == [("2024-06-10", 10.0)]
    assert len(actions) == 1
    assert actions[0].ex_date == "2024-06-10"
    assert actions[0].split_ratio == 10.0

    # Pre-splice bars are scaled 10x to continuous NoAdjust
    assert abs(repaired[0].close - 170.0) < 1e-3
    assert abs(repaired[1].close - 171.0) < 1e-3
    assert repaired[0].volume == 5_000_000

    # Save to MarketDataStore + StateDatabase -> FORWARD adjust should be completely seamless!
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    store.save_bars(repaired, session=TradeSessionFilter.INTRADAY)
    db.upsert_corp_actions(actions)

    fwd = store.load_bars("NVDA.US", Period.DAY, adjust=AdjustMode.FORWARD)
    assert [round(b.close, 2) for b in fwd] == [17.0, 17.1, 16.9, 120.0, 121.0]

    # Future Tushare split-adjusted bar written with unadjust_bars_with_splits preserves NoAdjust parity
    future_ts = _mk_us_bars("NVDA.US", [("2022-11-29", 16.5, 60_000_000)])
    unadj = unadjust_bars_with_splits(future_ts, actions)
    assert abs(unadj[0].close - 165.0) < 1e-3
    assert unadj[0].volume == 6_000_000


def test_reconcile_ignores_true_biotech_jump_and_tushare_partial_batch() -> None:
    """True +120% market moves (both local & Tushare jump) and Tushare partial-batch quirks produce 0 false splits."""
    local = _mk_us_bars(
        "INSM.US",
        [
            ("2024-05-27", 22.0, 1_000_000),
            ("2024-05-28", 48.4, 5_000_000),  # Real +120% clinical trial jump
        ],
    )
    ts_daily = [
        {"trade_date": "20240527", "close": 22.0},
        {"trade_date": "20240528", "close": 48.4},
    ]
    _, actions, summary = reconcile_split_and_splice_bars("INSM.US", Market.US, local, ts_daily)
    assert actions == []
    assert summary["splice_fixes"] == []
    assert summary["splits"] == []

    # SOXX-like Tushare partial-batch quirk: Tushare drops 3x on Nov 2 while local drops 3x on Nov 5
    soxx_local = _mk_us_bars(
        "SOXX.US",
        [
            ("2026-10-30", 471.0, 1_000_000),
            ("2026-11-02", 453.0, 1_000_000),
            ("2026-11-04", 450.0, 1_000_000),
            ("2026-11-05", 132.0, 3_000_000),
        ],
    )
    soxx_ts = [
        {"trade_date": "20261030", "close": 471.0},
        {"trade_date": "20261102", "close": 151.0},  # Tushare partial-batch jump
        {"trade_date": "20261104", "close": 150.0},
        {"trade_date": "20261105", "close": 132.0},
    ]
    _, actions2, summary2 = reconcile_split_and_splice_bars("SOXX.US", Market.US, soxx_local, soxx_ts)
    assert summary2["splice_fixes"] == []
    assert summary2["splits"] == [("2026-11-05", 3.0)]
    assert len(actions2) == 1


def test_us_macro_bundle_and_adj_bars_offline(tmp_path: Path) -> None:
    """Verify MacroDataStore.get_us_macro_bundle and load_us_adj_day_bars operate strictly offline."""
    macro = MacroDataStore(tmp_path / "data")
    start = datetime(2025, 1, 2, tzinfo=timezone.utc)

    tycr_rows, trycr_rows, tbr_rows, hyg_rows, ief_rows = [], [], [], [], []
    for i in range(70):
        d8 = (start + timedelta(days=i)).strftime("%Y%m%d")
        tycr_rows.append({"date": d8, "y2": 4.5 - 0.01 * i, "y10": 4.6 - 0.005 * i})
        trycr_rows.append({"date": d8, "y10": 2.2 - 0.004 * i})
        tbr_rows.append({"date": d8, "w4_ce": 4.3, "w52_ce": 4.0 + 0.005 * i})
        hyg_px = 78.0 * (1.0 + 0.001 * i)
        ief_px = 95.0
        hyg_rows.append({"ts_code": "HYG", "trade_date": d8, "open": hyg_px, "high": hyg_px, "low": hyg_px, "close": hyg_px, "vol": 1e6, "amount": hyg_px * 1e6})
        ief_rows.append({"ts_code": "IEF", "trade_date": d8, "open": ief_px, "high": ief_px, "low": ief_px, "close": ief_px, "vol": 1e6, "amount": ief_px * 1e6})

    macro.upsert_rows("macro", "US_TYCR", tycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TRYCR", trycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TBR", tbr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("us_daily_adj", "HYG.US", hyg_rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date")
    macro.upsert_rows("us_daily_adj", "IEF.US", ief_rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date")

    bars = macro.load_us_adj_day_bars("HYG.US")
    assert len(bars) == 70
    assert bars[0].market == Market.US

    bundle = macro.get_us_macro_bundle()
    assert len(bundle["dy2_60d_by_date"]) == 10
    assert len(bundle["dreal10_60d_by_date"]) == 10
    assert len(bundle["breakeven10_by_date"]) == 70
    assert len(bundle["tbr_slope_by_date"]) == 70
    assert len(bundle["credit_ratio_mom60_by_date"]) == 10
    # 2Y fell by 0.60 over 60 steps -> negative dy2_60d
    last_d = sorted(bundle["dy2_60d_by_date"].keys())[-1]
    assert bundle["dy2_60d_by_date"][last_d] < -0.5
    assert bundle["credit_ratio_mom60_by_date"][last_d] > 0.0


def test_us_macro_all_weather_strategy_and_scorers_offline(tmp_path: Path) -> None:
    """Verify UsMacroAllWeatherStrategy + score_us_macro_regime + score_us_cross_asset_etfs + score_us_stocks."""
    from cairn.backtest.engine import BacktestEngine
    from cairn.research.rotation_scores import (
        score_us_cross_asset_etfs,
        score_us_macro_regime,
        score_us_stocks,
    )
    from cairn.strategy import STRATEGY_REGISTRY, create_strategy

    assert "us_macro_all_weather" in STRATEGY_REGISTRY

    macro = MacroDataStore(tmp_path / "data")
    db = StateDatabase(tmp_path / "data" / "state.sqlite")
    store = MarketDataStore(tmp_path / "data", db)
    start = datetime(2024, 1, 2, tzinfo=timezone.utc)

    # 1. Seed US macro tables (70 days) -> easing rates in first 50d, tightening shock at end
    tycr_rows, trycr_rows, tbr_rows = [], [], []
    for i in range(80):
        d8 = (start + timedelta(days=i)).strftime("%Y%m%d")
        shock = 0.0 if i < 65 else 0.60
        tycr_rows.append({"date": d8, "y2": 4.2 + shock, "y10": 4.5 + shock * 0.5})
        trycr_rows.append({"date": d8, "y10": 1.9 + shock})
        tbr_rows.append({"date": d8, "w4_ce": 4.1, "w52_ce": 4.2 + shock * 1.2})
    macro.upsert_rows("macro", "US_TYCR", tycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TRYCR", trycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TBR", tbr_rows, unique_cols=["date"], sort_col="date")

    # Seed SPY / QQQ / SHY us_daily_adj
    for sym, drift in [("SPY.US", 0.0015), ("QQQ.US", 0.0025), ("SHY.US", 0.0001)]:
        rows = []
        for i in range(80):
            d8 = (start + timedelta(days=i)).strftime("%Y%m%d")
            px = 100.0 * ((1.0 + drift) ** i)
            rows.append(
                {
                    "ts_code": sym[:-3],
                    "trade_date": d8,
                    "open": px,
                    "high": px * 1.005,
                    "low": px * 0.995,
                    "close": px,
                    "pre_close": px / (1.0 + drift),
                    "vol": 1e6,
                    "amount": px * 1e6,
                }
            )
        macro.upsert_rows("us_daily_adj", sym, rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date")

    # Test UsMacroAllWeatherStrategy via BacktestEngine
    spy_bars = macro.load_us_adj_day_bars("SPY.US")
    bundle = macro.get_us_macro_bundle()
    strat = create_strategy("us_macro_all_weather", params={"trend_ma_period": 10, "rebalance_days": 1})
    res = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0).run(
        "SPY.US",
        Period.DAY,
        spy_bars,
        strat,
        record_indicators=True,
        initial_state={"us_macro_all_weather": bundle},
    )
    assert "TARGET_WEIGHT_PCT" in res.indicator_series
    tws = [v for _, v in res.indicator_series["TARGET_WEIGHT_PCT"]]
    assert max(tws) == 100.0
    assert min(tws) < 60.0  # Shock at end reduces weight

    # Test score_us_macro_regime & score_us_cross_asset_etfs
    m_snap = score_us_macro_regime(macro, target_symbol="SPY.US", trend_ma_period=10)
    assert m_snap.total_pillars == 5
    assert m_snap.votes <= 2  # Tightening shock active at end

    etf_snap = score_us_cross_asset_etfs(
        macro,
        symbols=[("SPY.US", "标普500"), ("QQQ.US", "纳指100"), ("SHY.US", "短美债")],
        top_k=1,
        trend_ma_period=20,
    )
    assert etf_snap.rows[0].symbol == "QQQ.US"
    assert etf_snap.target_allocations == {"QQQ.US": 100.0}

    # 2. Seed 6 synthetic US stocks (260 days + 10 quarters of 单季报) for score_us_stocks
    base_d = datetime(2023, 6, 1, tzinfo=timezone.utc)
    for idx in range(6):
        sym = f"TST{idx}.US"
        drift = 0.0020 if idx == 0 else (-0.0005 if idx == 5 else 0.0003 * (3 - idx))
        intra_bias = 0.004 if idx == 0 else (-0.003 if idx == 5 else 0.0)
        bars = []
        for d_i in range(260):
            dt = base_d + timedelta(days=d_i)
            c = 50.0 * ((1.0 + drift) ** d_i)
            o = c / (1.0 + intra_bias)
            bars.append(
                Bar(
                    symbol=sym,
                    market=Market.US,
                    period=Period.DAY,
                    timestamp=dt,
                    open=o,
                    high=max(o, c) * 1.005,
                    low=min(o, c) * 0.995,
                    close=c,
                    volume=1_000_000,
                    raw_volume=1_000_000,
                    turnover=c * 1_000_000,
                    session="normal",
                )
            )
        store.save_bars(bars, session=TradeSessionFilter.INTRADAY)

        f_rows = []
        for q in range(10):
            ed = (datetime(2022, 3, 31) + timedelta(days=91 * q)).strftime("%Y%m%d")
            nd = (datetime(2022, 4, 25) + timedelta(days=91 * q)).strftime("%Y%m%d")
            eps = (1.0 + 0.35 * q) if idx == 0 else (2.0 - 0.15 * q if idx == 5 else 1.5 + 0.02 * q)
            gm = 0.72 if idx == 0 else (0.18 if idx == 5 else 0.45)
            f_rows.append(
                {
                    "ts_code": sym[:-3],
                    "end_date": ed,
                    "notice_date": nd,
                    "ind_type": f"Q{(q % 4) + 1}",
                    "date_type": "单季报",
                    "report_type": "单季报",
                    "security_name_abbr": f"测试美股{idx}",
                    "operate_income": 1e9,
                    "gross_profit": 1e9 * gm,
                    "basic_eps": eps,
                }
            )
        macro.upsert_rows(
            "us_fina_indicator",
            sym,
            f_rows,
            unique_cols=["ts_code", "end_date", "ind_type", "report_type"],
            sort_col="end_date",
        )

    st_snap = score_us_stocks(macro, store, top_n=2)
    assert st_snap.total_stocks == 6
    assert st_snap.top_stocks[0].symbol == "TST0.US"
    assert st_snap.bottom_stocks[0].symbol == "TST5.US"
