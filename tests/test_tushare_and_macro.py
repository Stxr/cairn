"""Offline unit tests for Tushare converters, MacroDataStore, and /api/macro/csi300-etf-ratio."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import Market, Period
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import (
    MacroDataStore,
    adj_factors_to_corp_actions,
    cairn_to_tushare_code,
    classify_cn_symbol,
    tushare_daily_to_bars,
    tushare_mins_to_bars,
)
from cairn.web.app import create_app


def test_tushare_symbol_mapping_and_bar_conversions() -> None:
    assert classify_cn_symbol("000300.SH") == "index"
    assert classify_cn_symbol("399006.SZ") == "index"
    assert classify_cn_symbol("510300.SH") == "etf"
    assert classify_cn_symbol("159919.SZ") == "etf"
    assert classify_cn_symbol("600519.SH") == "stock"

    assert cairn_to_tushare_code("700.HK") == ("00700.HK", Market.HK)
    assert cairn_to_tushare_code("HSI.HK") == (None, Market.HK)
    assert cairn_to_tushare_code("AAPL.US") == ("AAPL", Market.US)
    assert cairn_to_tushare_code(".SPX.US") == (None, Market.US)
    assert cairn_to_tushare_code("600519.SH") == ("600519.SH", Market.CN)

    # CN daily: vol is in lots (x100 -> shares), amount is in 千元 (x1000 -> RMB)
    cn_bars = tushare_daily_to_bars(
        "600519.SH",
        Market.CN,
        [{"trade_date": "20261127", "open": 1470.0, "high": 1480.0, "low": 1455.0, "close": 1472.36, "vol": 39808.35, "amount": 5849112.431}],
        is_cn_lot_vol=True,
    )
    assert len(cn_bars) == 1
    assert cn_bars[0].period == Period.DAY
    assert cn_bars[0].raw_volume == 39808
    assert cn_bars[0].volume == 3980835
    assert cn_bars[0].turnover == 5849112431.0

    # CN stk_mins: vol is already in shares, amount is already in RMB
    min_bars = tushare_mins_to_bars(
        "600519.SH",
        [{"trade_time": "2026-11-26 09:30:00", "open": 1470.0, "high": 1470.0, "low": 1470.0, "close": 1470.0, "vol": 55500, "amount": 81585000.0}],
    )
    assert len(min_bars) == 1
    assert min_bars[0].volume == 55500
    assert min_bars[0].raw_volume == 555
    assert min_bars[0].turnover == 81585000.0

    # Adj factor synthesis (cash dividend vs split)
    actions = adj_factors_to_corp_actions(
        "600519.SH",
        [
            {"trade_date": "20260601", "adj_factor": 10.0},
            {"trade_date": "20260602", "adj_factor": 10.2},  # +2% -> cash dividend
            {"trade_date": "20260603", "adj_factor": 15.3},  # 1.5x -> split
        ],
        {"20260601": 1500.0, "20260602": 1470.0},
    )
    assert len(actions) == 2
    assert actions[0].ex_date == "2026-06-02"
    assert actions[0].split_ratio == 1.0
    assert actions[0].cash_dividend > 0
    assert actions[1].ex_date == "2026-06-03"
    assert actions[1].split_ratio == 1.5


def test_macro_csi300_etf_ratio_calculation_and_api(tmp_path: Path) -> None:
    secret_tok = "TS_SECRET_TOKEN_NEVER_LEAK_999"
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        TUSHARE_TOKEN=secret_tok,
    )
    settings.ensure_dirs()
    db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, db)
    macro = MacroDataStore(settings.cairn_data_dir)

    # Seed 2 trading days of CSI 300 index basic & daily
    # Day 1: float_mv = 40万亿 = 400,000亿元; Day 2: float_mv = 50万亿 = 500,000亿元
    macro.upsert_rows(
        "index_dailybasic",
        "000300.SH",
        [
            {"ts_code": "000300.SH", "trade_date": "20261126", "total_mv": 52e12, "float_mv": 40e12, "pe_ttm": 13.0, "pb": 1.3},
            {"ts_code": "000300.SH", "trade_date": "20261127", "total_mv": 65e12, "float_mv": 50e12, "pe_ttm": 13.7, "pb": 1.35},
        ],
        unique_cols=["ts_code", "trade_date"],
    )
    macro.upsert_rows(
        "index_daily",
        "000300.SH",
        [
            {"ts_code": "000300.SH", "trade_date": "20261126", "close": 3900.0},
            {"ts_code": "000300.SH", "trade_date": "20261127", "close": 4063.0},
        ],
        unique_cols=["ts_code", "trade_date"],
    )

    # Seed two ETFs:
    # 510300.SH: 500亿份 (5,000,000 万份) * 4.0元 = 2,000亿元 on Day 1 & Day 2
    # 159919.SZ: 250亿份 (2,500,000 万份) * 4.0元 = 1,000亿元 on Day 1 & Day 2
    # Total ETF MV = 3,000亿元 -> Day 1 ratio = 3000/400000 = 0.75%, Day 2 ratio = 3000/500000 = 0.60%
    for code, share_wan in [("510300.SH", 5_000_000.0), ("159919.SZ", 2_500_000.0)]:
        macro.upsert_rows(
            "fund_share",
            code,
            [
                {"ts_code": code, "trade_date": "20261126", "fd_share": share_wan},
                {"ts_code": code, "trade_date": "20261127", "fd_share": share_wan},
            ],
            unique_cols=["ts_code", "trade_date"],
        )
        macro.upsert_rows(
            "fund_nav",
            code,
            [
                {"ts_code": code, "nav_date": "20261126", "unit_nav": 4.0},
                {"ts_code": code, "nav_date": "20261127", "unit_nav": 4.0},
            ],
            unique_cols=["ts_code", "nav_date"],
            sort_col="nav_date",
        )

    app = create_app(
        settings=settings,
        state_db=db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r = client.get("/api/macro/csi300-etf-ratio")
    assert r.status_code == 200
    assert secret_tok not in r.text
    body = r.json()
    assert body["ready"] is True
    assert len(body["series"]) == 2
    assert body["series"][0]["date"] == "2026-11-26"
    assert body["series"][0]["etf_total_mv_yi"] == 3000.0
    assert body["series"][0]["ratio_pct"] == 0.75
    assert body["series"][1]["date"] == "2026-11-27"
    assert body["series"][1]["ratio_pct"] == 0.6
    assert body["summary"]["latest_ratio_pct"] == 0.6
    assert body["summary"]["max_ratio_pct"] == 0.75
    assert body["summary"]["latest_csi300_close"] == 4063.0
