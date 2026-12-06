"""Offline unit tests for Tushare converters, MacroDataStore, and /api/macro/csi300-etf-ratio."""

from __future__ import annotations

from pathlib import Path

import pytest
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
    # Left-endpoint normalization merges 09:30 auction + 09:31 -> 09:30, shifts 11:30 -> 11:29,
    # shifts 13:01 -> 13:00, and keeps 15:00 closing auction intact.
    min_bars = tushare_mins_to_bars(
        "600519.SH",
        [
            {"trade_time": "2026-11-27 09:30:00", "open": 1470.0, "high": 1470.0, "low": 1470.0, "close": 1470.0, "vol": 49100, "amount": 72177000.0},
            {"trade_time": "2026-11-27 09:31:00", "open": 1468.0, "high": 1471.0, "low": 1461.0, "close": 1462.5, "vol": 58300, "amount": 85315000.0},
            {"trade_time": "2026-11-27 11:30:00", "open": 1465.0, "high": 1466.0, "low": 1464.0, "close": 1465.5, "vol": 12000, "amount": 17580000.0},
            {"trade_time": "2026-11-27 13:01:00", "open": 1466.0, "high": 1467.0, "low": 1465.0, "close": 1466.5, "vol": 15000, "amount": 21990000.0},
            {"trade_time": "2026-11-27 15:00:00", "open": 1472.36, "high": 1472.36, "low": 1472.36, "close": 1472.36, "vol": 44600, "amount": 65667256.0},
        ],
    )
    from zoneinfo import ZoneInfo

    tz_cn = ZoneInfo("Asia/Shanghai")
    hms = [b.timestamp.astimezone(tz_cn).strftime("%H:%M") for b in min_bars]
    assert hms == ["09:30", "11:29", "13:00", "15:00"]
    assert min_bars[0].open == 1470.0
    assert min_bars[0].high == 1471.0
    assert min_bars[0].low == 1461.0
    assert min_bars[0].close == 1462.5
    assert min_bars[0].volume == 49100 + 58300
    assert min_bars[0].raw_volume == 1074
    assert min_bars[0].turnover == 72177000.0 + 85315000.0

    # Raw unaligned mode preserves original 5 timestamps when requested
    raw_min_bars = tushare_mins_to_bars(
        "600519.SH",
        [
            {"trade_time": "2026-11-27 09:30:00", "open": 1470.0, "high": 1470.0, "low": 1470.0, "close": 1470.0, "vol": 49100, "amount": 72177000.0},
            {"trade_time": "2026-11-27 09:31:00", "open": 1468.0, "high": 1471.0, "low": 1461.0, "close": 1462.5, "vol": 58300, "amount": 85315000.0},
        ],
        align_left_endpoint=False,
    )
    assert [b.timestamp.astimezone(tz_cn).strftime("%H:%M") for b in raw_min_bars] == ["09:30", "09:31"]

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


def test_tushare_phase6_cache_window_skip_logic() -> None:
    import importlib.util
    from datetime import date

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "sync_tushare_archive.py"
    spec = importlib.util.spec_from_file_location("sync_tushare_archive", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cov_earliest = date(2023, 11, 1)
    cov_latest = date(2026, 11, 27)  # Friday

    # Fully inside cached span -> skip
    assert mod._is_window_covered_locally(date(2024, 1, 1), date(2024, 1, 30), cov_earliest, cov_latest) is True
    # Trailing Saturday covered by Friday within 3-day weekend tolerance -> skip
    assert mod._is_window_covered_locally(date(2026, 10, 30), date(2026, 11, 28), cov_earliest, cov_latest) is True
    # Straddles earlier boundary -> must NOT skip
    assert mod._is_window_covered_locally(date(2023, 10, 15), date(2023, 11, 13), cov_earliest, cov_latest) is False
    # Older than Longbridge 3y floor -> must NOT skip
    assert mod._is_window_covered_locally(date(2022, 5, 1), date(2022, 5, 30), cov_earliest, cov_latest) is False
    # No local coverage -> must NOT skip
    assert mod._is_window_covered_locally(date(2026, 10, 30), date(2026, 11, 28), None, None) is False


def test_tushare_sync_symbol_cn_etf_fund_adj_and_incremental_split(tmp_path: Path) -> None:
    """Syncing a CN ETF via Tushare must pull `fund_adj` into `corp_actions` and eliminate split cliffs."""
    from datetime import datetime, timezone

    from cairn.core.models import AdjustMode
    from cairn.data.tushare import TushareSyncer

    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)
    macro = MacroDataStore(tmp_path)

    all_daily = [
        {"ts_code": "159558.SZ", "trade_date": "20260707", "open": 3.99, "high": 4.225, "low": 3.975, "close": 4.148, "vol": 4238782.41, "amount": 1744000.0},
        {"ts_code": "159558.SZ", "trade_date": "20260708", "open": 4.138, "high": 4.35, "low": 3.975, "close": 4.215, "vol": 5711734.19, "amount": 2380400.0},
        {"ts_code": "159558.SZ", "trade_date": "20260709", "open": 1.44, "high": 1.546, "low": 1.415, "close": 1.546, "vol": 15837801.82, "amount": 2327800.0},
    ]
    all_adj = [
        {"ts_code": "159558.SZ", "trade_date": "20260707", "adj_factor": 1.0},
        {"ts_code": "159558.SZ", "trade_date": "20260708", "adj_factor": 1.0},
        {"ts_code": "159558.SZ", "trade_date": "20260709", "adj_factor": 3.0},
    ]

    class _FakeTushareClient:
        def __init__(self) -> None:
            self.total_requests = 0
            self.calls: list[tuple[str, str, str]] = []

        def query_date_paginated(
            self,
            api_name: str,
            params: dict[str, object],
            *,
            date_field: str = "trade_date",
            start_date: str,
            end_date: str,
            page_size_hint: int = 1900,
        ) -> list[dict[str, object]]:
            self.total_requests += 1
            self.calls.append((api_name, start_date, end_date))
            pool = all_daily if api_name == "fund_daily" else all_adj
            return [r for r in pool if start_date <= str(r[date_field]) <= end_date]

    client = _FakeTushareClient()
    syncer = TushareSyncer(client=client, store=store, state_db=db, macro=macro)  # type: ignore[arg-type]

    # 1) Initial sync strictly BEFORE split date (2026-07-07 ~ 2026-07-08)
    syncer.sync_symbol(
        symbol="159558.SZ",
        period=Period.DAY,
        start_dt=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end_dt=datetime(2026, 7, 8, 12, 0, tzinfo=timezone.utc),
    )
    assert db.get_corp_actions("159558.SZ") == []
    assert any(api == "fund_adj" for api, _, _ in client.calls)

    # 2) Seed a stale 1-day-early `tushare_fund_nav` split (conversion date 2026-07-08 vs exchange ex-date 2026-07-09)
    #    and verify `fund_adj` replaces it cleanly instead of double-adjusting.
    from cairn.core.models import CorpAction

    db.upsert_corp_actions(
        [
            CorpAction(
                symbol="159558.SZ",
                ex_date="2026-07-08",
                cash_dividend=0.0,
                split_ratio=3.0,
                source="tushare_fund_nav",
            )
        ]
    )

    # 3) Narrow incremental sync covering ONLY from the ex-split day onward (2026-07-09+)
    syncer.sync_symbol(
        symbol="159558.SZ",
        period=Period.DAY,
        start_dt=datetime(2026, 7, 9, tzinfo=timezone.utc),
        end_dt=datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc),
    )

    actions = db.get_corp_actions("159558.SZ")
    assert len(actions) == 1
    assert actions[0].ex_date == "2026-07-09"
    assert actions[0].split_ratio == 3.0
    assert actions[0].cash_dividend == 0.0
    assert actions[0].source == "tushare_fund_adj"

    # Raw NoAdjust invariant preserved; Forward adjust scales pre-split bar cleanly by 1/3
    raw_bars = store.load_bars("159558.SZ", Period.DAY, adjust=AdjustMode.NONE)
    fwd_bars = store.load_bars("159558.SZ", Period.DAY, adjust=AdjustMode.FORWARD)
    assert [round(b.close, 3) for b in raw_bars] == [4.148, 4.215, 1.546]
    assert [round(b.close, 3) for b in fwd_bars] == [round(4.148 / 3.0, 3), round(4.215 / 3.0, 3), 1.546]
    assert fwd_bars[1].volume == raw_bars[1].volume * 3


def test_is_window_covered_locally_does_not_skip_new_weekdays() -> None:
    """Weekend Sat/Sun snaps back to Friday, but new weekdays (Mon..Fri) must NEVER be falsely skipped."""
    from datetime import date

    from cairn.data.tushare import is_window_covered_locally

    cov_earliest = date(2023, 11, 1)
    fri = date(2026, 11, 27)  # Friday
    sat = date(2026, 11, 28)  # Saturday
    sun = date(2026, 11, 29)  # Sunday
    mon = date(2026, 11, 30)  # Monday
    tue = date(2026, 12, 1)   # Tuesday

    # Friday covers Saturday & Sunday
    assert is_window_covered_locally(date(2026, 11, 1), fri, cov_earliest, fri) is True
    assert is_window_covered_locally(date(2026, 11, 1), sat, cov_earliest, fri) is True
    assert is_window_covered_locally(date(2026, 11, 1), sun, cov_earliest, fri) is True
    # Friday must NOT cover Monday; Monday must NOT cover Tuesday
    assert is_window_covered_locally(date(2026, 11, 1), mon, cov_earliest, fri) is False
    assert is_window_covered_locally(date(2026, 11, 1), tue, cov_earliest, mon) is False


def test_sync_macro_incremental_heals_null_float_mv_and_marks_lagging_etf_shares(tmp_path: Path) -> None:
    """Tushare incremental macro sync overwrites PE-only rows with full `float_mv`,
    and CSI300 ETF ratio marks T-1 shares to T-day price when exchange `fund_share` lags 1 day."""
    from cairn.data.tushare import TushareSyncer

    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)
    macro = MacroDataStore(tmp_path, market_store=store)

    # Seed prior Tushare row on 20261127 + partial `cn_macro_free` PE-only rows on 20261130 & 20261201
    macro.upsert_rows(
        "index_dailybasic",
        "000300.SH",
        [
            {"ts_code": "000300.SH", "trade_date": "20261127", "total_mv": 65e12, "float_mv": 50e12, "pe": 14.0, "pe_ttm": 13.7, "pb": 1.35},
            {"ts_code": "000300.SH", "trade_date": "20261130", "pe": 13.4, "pe_ttm": 13.4},
            {"ts_code": "000300.SH", "trade_date": "20261201", "pe": 13.3, "pe_ttm": 13.3},
        ],
        unique_cols=["ts_code", "trade_date"],
    )
    macro.upsert_rows(
        "fund_share",
        "510300.SH",
        [{"ts_code": "510300.SH", "trade_date": "20261127", "fd_share": 5_000_000.0}],
        unique_cols=["ts_code", "trade_date"],
    )
    macro.upsert_rows(
        "fund_nav",
        "510300.SH",
        [{"ts_code": "510300.SH", "nav_date": "20261127", "unit_nav": 4.0}],
        unique_cols=["ts_code", "nav_date"],
        sort_col="nav_date",
    )

    # Before incremental sync, report is stuck at 2026-11-27 because 1130/1201 lack `float_mv`
    rep_before = macro.build_csi300_etf_ratio_report()
    assert rep_before["summary"]["latest_date"] == "2026-11-27"

    class _FakeMacroClient:
        def __init__(self) -> None:
            self.total_requests = 0
            self.rate_limit_hits = 0

        def query(self, api_name: str, params: dict[str, object] | None = None, fields: str = "") -> list[dict[str, object]]:
            self.total_requests += 1
            if api_name == "sf_month":
                return [{"month": "202611", "inc_month": 25000.0}]
            return []

        def query_date_paginated(
            self,
            api_name: str,
            params: dict[str, object],
            *,
            date_field: str = "trade_date",
            start_date: str,
            end_date: str,
            fields: str = "",
            page_size_hint: int = 1900,
        ) -> list[dict[str, object]]:
            self.total_requests += 1
            if api_name == "index_dailybasic" and params.get("ts_code") == "000300.SH":
                return [
                    {"ts_code": "000300.SH", "trade_date": "20261130", "total_mv": 65e12, "float_mv": 50e12, "pe": 13.4, "pe_ttm": 13.4, "pb": 1.34},
                    {"ts_code": "000300.SH", "trade_date": "20261201", "total_mv": 66e12, "float_mv": 50e12, "pe": 13.3, "pe_ttm": 13.3, "pb": 1.33},
                ]
            if api_name == "fund_share" and params.get("ts_code") == "510300.SH":
                # Simulate real SSE/SZSE T+1 lag: share published through 20261130, not yet 20261201
                return [{"ts_code": "510300.SH", "trade_date": "20261130", "fd_share": 6_000_000.0}]
            if api_name == "fund_nav" and params.get("ts_code") == "510300.SH":
                return [
                    {"ts_code": "510300.SH", "nav_date": "20261130", "unit_nav": 4.0},
                    {"ts_code": "510300.SH", "nav_date": "20261201", "unit_nav": 5.0},
                ]
            return []

    syncer = TushareSyncer(client=_FakeMacroClient(), store=store, state_db=db, macro=macro)  # type: ignore[arg-type]
    sync_res = syncer.sync_macro_incremental(scopes={"csi300"}, lookback_days=15)
    assert sync_res["errors"] == {}
    assert sync_res["updated"]["index_dailybasic:000300.SH"] == 2
    assert sync_res["updated"]["fund_share:510300.SH"] == 1
    assert sync_res["updated"]["macro:SF_MONTH"] == 1

    # After incremental sync, latest_date advances to 2026-12-01, and 2026-12-01 marks
    # 600亿份 (from 11-30) * 5.0元 (12-01 nav) = 3,000亿 / 500,000亿 = 0.60%
    rep_after = macro.build_csi300_etf_ratio_report()
    assert rep_after["summary"]["latest_date"] == "2026-12-01"
    assert rep_after["series"][-1]["etf_total_mv_yi"] == 3000.0
    assert rep_after["series"][-1]["ratio_pct"] == 0.6
    etf_510300 = next(e for e in rep_after["etfs"] if e["ts_code"] == "510300.SH")
    assert etf_510300["latest_share_date"] == "2026-11-30"

    fresh = macro.get_freshness_summary()
    assert fresh["csi300_float_mv"] == "2026-12-01"
    assert fresh["cn_macro"]["SF_MONTH"] == "2026-11"


def test_macro_signal_supports_etf_flow_regime() -> None:
    from cairn.service.macro_signal_service import SUPPORTED_DAILY_MACRO_STRATEGIES

    assert "etf_flow_regime" in SUPPORTED_DAILY_MACRO_STRATEGIES


def test_free_csi300_etf_ratio_refresher_zero_token_end_to_end(tmp_path: Path) -> None:
    """Zero-token refresher updates `000300.SH` float_mv, SSE/push2 ETF shares & Tiantian NAV
    without overwriting existing richer Tushare rows, and produces a valid updated ratio report."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    import httpx

    from cairn.data.cn_macro_free import (
        parse_eastmoney_fund_lsjz,
        parse_eastmoney_push2_etf_share,
        parse_eastmoney_push2_index_mv,
        parse_sse_etf_shares,
        refresh_csi300_etf_ratio_free,
    )

    # 1) Pure parser checks
    ts_close = int(datetime(2026, 12, 2, 16, 11, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    mv = parse_eastmoney_push2_index_mv(
        {"data": {"f86": ts_close, "f117": 48_968_244_816_443.82, "f116": 51_627_046_272_241.7, "f85": 3.36e12, "f84": 3.57e12}},
        require_post_close=False,
    )
    assert mv is not None
    assert mv["trade_date"] == "20261202"
    assert mv["float_mv"] == 48_968_244_816_443.82

    sse_map = parse_sse_etf_shares(
        [
            {"STAT_DATE": "2026-12-01", "SEC_CODE": "510300", "TOT_VOL": "5610288.77"},
            {"STAT_DATE": "2026-12-01", "SEC_CODE": "510010", "TOT_VOL": "12652.44"},
        ],
        {"510300.SH", "510310.SH"},
    )
    assert list(sse_map.keys()) == ["510300.SH"]
    assert sse_map["510300.SH"][0]["fd_share"] == 5610288.77

    sz_sh = parse_eastmoney_push2_etf_share(
        {"data": {"f84": 21_386_916_608.0, "f86": ts_close}},
        ts_code="159919.SZ",
        share_date="20261201",
    )
    assert sz_sh is not None
    assert sz_sh["trade_date"] == "20261201"
    assert round(sz_sh["fd_share"], 2) == 2138691.66

    navs = parse_eastmoney_fund_lsjz(
        {"Data": {"LSJZList": [{"FSRQ": "2026-12-02", "DWJZ": "4.16", "LJJZ": "1.87"}]}},
        ts_code="510300.SH",
    )
    assert len(navs) == 1 and navs[0]["nav_date"] == "20261202" and navs[0]["unit_nav"] == 4.16

    # 2) End-to-end mocked HTTP refresh enriching a PE-only `000300.SH` row
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)
    macro = MacroDataStore(tmp_path, market_store=store)
    macro.upsert_rows(
        "index_dailybasic",
        "000300.SH",
        [
            {"ts_code": "000300.SH", "trade_date": "20261201", "total_mv": 65e12, "float_mv": 49e12, "pe": 13.3, "pe_ttm": 13.3},
            {"ts_code": "000300.SH", "trade_date": "20261202", "pe": 13.25, "pe_ttm": 13.25},  # PE-only row missing float_mv
        ],
        unique_cols=["ts_code", "trade_date"],
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "push2.eastmoney.com" in url:
            secid = request.url.params.get("secid", "")
            if secid == "1.000300":
                return httpx.Response(200, json={"data": {"f86": ts_close, "f117": 50e12, "f116": 66e12, "f85": 3.36e12}})
            if secid == "0.159919":
                return httpx.Response(200, json={"data": {"f86": ts_close, "f84": 20_000_000_000.0}})
            return httpx.Response(200, json={"data": {"f86": ts_close, "f84": 10_000_000_000.0}})
        if "query.sse.com.cn" in url:
            if request.url.params.get("STAT_DATE") == "2026-12-01":
                return httpx.Response(
                    200,
                    json={
                        "result": [
                            {"STAT_DATE": "2026-12-01", "SEC_CODE": "510300", "TOT_VOL": "5000000.0"},
                            {"STAT_DATE": "2026-12-01", "SEC_CODE": "510310", "TOT_VOL": "3000000.0"},
                            {"STAT_DATE": "2026-12-01", "SEC_CODE": "510330", "TOT_VOL": "2000000.0"},
                        ]
                    },
                )
            return httpx.Response(200, json={"result": []})
        if "api.fund.eastmoney.com" in url:
            return httpx.Response(
                200,
                json={
                    "Data": {
                        "LSJZList": [
                            {"FSRQ": "2026-12-02", "DWJZ": "4.0", "LJJZ": "1.8"},
                            {"FSRQ": "2026-12-01", "DWJZ": "4.0", "LJJZ": "1.8"},
                        ]
                    }
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_cli:
        res = refresh_csi300_etf_ratio_free(macro, lookback_days=5, client=mock_cli, as_of=date(2026, 12, 2))

    assert res["errors"] == {}
    assert res["updated"]["CSI300_FLOAT_MV"] == 1
    assert res["updated"]["SSE_ETF_SHARE"] == 3
    assert res["updated"]["PUSH2_ETF_SHARE"] == 1
    assert res["updated"]["ETF_NAV"] == 8

    rep = macro.build_csi300_etf_ratio_report()
    assert rep["ready"] is True
    assert rep["summary"]["latest_date"] == "2026-12-02"
    # Preserved existing pe_ttm=13.25 on 2026-12-02 while adding float_mv=50万亿!
    assert rep["summary"]["latest_csi300_pe_ttm"] == 13.25
    # (500 + 300 + 200 + 200 亿份) * 4.0 元 = 4800 亿 / 500000 亿 = 0.96%
    assert rep["summary"]["latest_etf_total_mv_yi"] == 4800.0
    assert rep["summary"]["latest_ratio_pct"] == 0.96


def test_tushare_auth_error_redacts_token_and_short_circuits_macro_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired Tushare token must redact raw secret from error messages and abort macro batch on 1st call."""
    import httpx

    from cairn.data.tushare import TushareAuthError, TushareError, TushareHttpClient, TushareSyncer

    secret_token = "deadbeef1234567890abcdef1234567890abcdef1234567890abcdef12345678"
    call_count = 0

    class _FakeResp:
        status_code = 200
        text = ""

        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    class _FakeHttpxClient:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, _url: str, json: dict | None = None):  # noqa: A002
            nonlocal call_count
            call_count += 1
            return _FakeResp(self._payload)

    # 1) Token expired (code=-1) -> TushareAuthError with redacted token
    expired_payload = {"code": -1, "msg": f"您的token已失效: {secret_token}", "data": None}
    monkeypatch.setattr(httpx, "Client", lambda **_kw: _FakeHttpxClient(expired_payload))

    client = TushareHttpClient(token=secret_token, min_interval_seconds=0.0, max_retries=2)
    with pytest.raises(TushareAuthError) as exc_info:
        client.query("us_tycr", {})
    assert secret_token not in str(exc_info.value)
    assert "***" in str(exc_info.value)
    assert call_count == 1

    # 1b) Subsequent queries on the same client instance immediately re-raise without extra HTTP calls
    with pytest.raises(TushareAuthError):
        client.query("daily", {"ts_code": "000001.SZ"})
    assert call_count == 1

    # 2) sync_macro_incremental short-circuits after 1st auth error instead of firing 30 requests
    call_count = 0
    client_macro = TushareHttpClient(token=secret_token, min_interval_seconds=0.0, max_retries=2)
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)
    macro = MacroDataStore(tmp_path, market_store=store)
    syncer = TushareSyncer(client=client_macro, store=store, state_db=db, macro=macro)
    res = syncer.sync_macro_incremental(scopes={"us"}, lookback_days=7)

    assert call_count == 1
    assert list(res["errors"].keys()) == ["auth"]
    assert secret_token not in res["errors"]["auth"]
    assert "***" in res["errors"]["auth"]

    # 3) Per-interface permission error (no "token" in msg) remains regular TushareError (not auth abort)
    call_count = 0
    perm_payload = {"code": 40203, "msg": "抱歉，您没有接口访问权限，权限的具体详情访问...", "data": None}
    monkeypatch.setattr(httpx, "Client", lambda **_kw: _FakeHttpxClient(perm_payload))
    client2 = TushareHttpClient(token=secret_token, min_interval_seconds=0.0, max_retries=1)
    with pytest.raises(TushareError) as exc_info2:
        client2.query("us_tycr", {})
    assert not isinstance(exc_info2.value, TushareAuthError)


def test_cn_macro_free_tencent_and_szse_resilience_when_push2_disconnects(tmp_path: Path) -> None:
    """CSI 300 float_mv and SZ ETF fund_share must succeed via Tencent + SZSE even when Eastmoney push2 disconnects."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    import httpx

    from cairn.data.cn_macro_free import (
        parse_szse_etf_shares,
        parse_tencent_etf_share,
        parse_tencent_index_mv,
        refresh_csi300_etf_ratio_free,
    )

    def _make_qq_line(sym: str, ts14: str, float_mv_yi: str, shares_raw: str) -> str:
        fields = [""] * 80
        fields[0] = "1"
        fields[30] = ts14
        fields[44] = float_mv_yi
        fields[45] = float_mv_yi
        fields[72] = shares_raw
        fields[73] = shares_raw
        return f'v_{sym}="{"~".join(fields)}";\n'

    # 1) Pure parser checks for Tencent & SZSE
    qq_idx_text = _make_qq_line("sh000300", "20261204161409", "484033.42", "3360342083599")
    ok_idx, mv_row = parse_tencent_index_mv(qq_idx_text, require_post_close=False)
    assert ok_idx is True and mv_row is not None
    assert mv_row["trade_date"] == "20261204"
    assert mv_row["float_mv"] == 48_403_342_000_000.0
    assert mv_row["float_share"] == 3_360_342_083_599.0

    # Pre-close intraday quote for today returns (True, None) without triggering fallback error
    today_intraday = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d") + "103000"
    ok_intra, mv_intra = parse_tencent_index_mv(
        _make_qq_line("sh000300", today_intraday, "484033.42", "3360342083599"),
        require_post_close=True,
    )
    assert ok_intra is True and mv_intra is None

    # Malformed Tencent payload returns (False, None) so fallback runs
    assert parse_tencent_index_mv("v_sh000300=\"\";", require_post_close=False) == (False, None)

    szse_payload = [
        {
            "metadata": {
                "catalogid": "1945",
                "subname": "2026-12-04",
                "cols": {"dqgm": "当前规模<br>（万份）<br>（2026-12-04）"},
            },
            "data": [
                {
                    "sys_key": "<a href='http://www.szse.cn/market/trend/index.html?code=159919'><u>159919</u></a>",
                    "dqgm": "2,128,881.66",
                },
                {
                    "sys_key": "<a href='http://www.szse.cn/market/trend/index.html?code=158088'><u>158088</u></a>",
                    "dqgm": "4,679.01",
                },
            ],
        }
    ]
    szse_map = parse_szse_etf_shares(szse_payload, {"159919.SZ"})
    assert list(szse_map.keys()) == ["159919.SZ"]
    assert szse_map["159919.SZ"][0]["trade_date"] == "20261204"
    assert szse_map["159919.SZ"][0]["fd_share"] == 2_128_881.66
    assert szse_map["159919.SZ"][0]["market"] == "SZ"

    qq_etf_text = _make_qq_line("sz159919", "20261204161445", "909.78", "21356316676")
    qq_etf_row = parse_tencent_etf_share(qq_etf_text, ts_code="159919.SZ", share_date="20261204")
    assert qq_etf_row is not None
    assert qq_etf_row["trade_date"] == "20261204"
    assert qq_etf_row["fd_share"] == 2_135_631.6676

    # 2) End-to-end refresh where Eastmoney push2 ALWAYS disconnects (simulating production outage)
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)
    macro = MacroDataStore(tmp_path, market_store=store)
    macro.upsert_rows(
        "index_dailybasic",
        "000300.SH",
        [{"ts_code": "000300.SH", "trade_date": "20261204", "pe": 13.13, "pe_ttm": 13.13}],
        unique_cols=["ts_code", "trade_date"],
    )

    def _handler_primary(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "push2.eastmoney.com" in url:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if "qt.gtimg.cn" in url and "sh000300" in url:
            return httpx.Response(200, text=qq_idx_text)
        if "www.szse.cn" in url:
            return httpx.Response(200, json=szse_payload)
        if "query.sse.com.cn" in url:
            if request.url.params.get("STAT_DATE") == "2026-12-04":
                return httpx.Response(
                    200,
                    json={
                        "result": [
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510300", "TOT_VOL": "5793438.77"},
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510310", "TOT_VOL": "3367864.40"},
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510330", "TOT_VOL": "2344344.98"},
                        ]
                    },
                )
            return httpx.Response(200, json={"result": []})
        if "api.fund.eastmoney.com" in url:
            return httpx.Response(
                200,
                json={"Data": {"LSJZList": [{"FSRQ": "2026-12-04", "DWJZ": "4.10", "LJJZ": "1.90"}]}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler_primary)) as mock_cli:
        res = refresh_csi300_etf_ratio_free(macro, lookback_days=5, client=mock_cli, as_of=date(2026, 12, 6))

    assert res["errors"] == {}
    assert res["updated"]["CSI300_FLOAT_MV"] == 1
    assert res["updated"]["SSE_ETF_SHARE"] == 3
    assert res["updated"]["SZSE_ETF_SHARE"] == 1
    assert res["updated"]["PUSH2_ETF_SHARE"] == 0
    assert res["updated"]["ETF_NAV"] == 4

    idx_after = macro.read_table("index_dailybasic", "000300.SH")
    assert idx_after is not None
    row_04 = idx_after.filter(idx_after["trade_date"] == "20261204").to_dicts()[0]
    assert row_04["pe_ttm"] == 13.13
    assert row_04["float_mv"] == 48_403_342_000_000.0

    sz_after = macro.read_table("fund_share", "159919.SZ")
    assert sz_after is not None
    assert sz_after.to_dicts()[-1]["fd_share"] == 2_128_881.66

    # 3) Fallback test: when BOTH SZSE and Eastmoney push2 fail, Tencent qt.gtimg.cn fills 159919.SZ
    db2 = StateDatabase(tmp_path / "cairn_state2.sqlite")
    store2 = MarketDataStore(tmp_path / "m2", db2)
    macro2 = MacroDataStore(tmp_path / "m2", market_store=store2)

    def _handler_tencent_fallback(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "push2.eastmoney.com" in url or "www.szse.cn" in url:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if "qt.gtimg.cn" in url and "sh000300" in url:
            return httpx.Response(200, text=qq_idx_text)
        if "qt.gtimg.cn" in url and "sz159919" in url:
            return httpx.Response(200, text=qq_etf_text)
        if "query.sse.com.cn" in url:
            if request.url.params.get("STAT_DATE") == "2026-12-04":
                return httpx.Response(
                    200,
                    json={
                        "result": [
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510300", "TOT_VOL": "5793438.77"},
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510310", "TOT_VOL": "3367864.40"},
                            {"STAT_DATE": "2026-12-04", "SEC_CODE": "510330", "TOT_VOL": "2344344.98"},
                        ]
                    },
                )
            return httpx.Response(200, json={"result": []})
        if "api.fund.eastmoney.com" in url:
            return httpx.Response(
                200,
                json={"Data": {"LSJZList": [{"FSRQ": "2026-12-04", "DWJZ": "4.10", "LJJZ": "1.90"}]}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler_tencent_fallback)) as mock_cli2:
        res2 = refresh_csi300_etf_ratio_free(macro2, lookback_days=5, client=mock_cli2, as_of=date(2026, 12, 6))

    assert res2["errors"] == {}
    assert res2["updated"]["SZSE_ETF_SHARE"] == 0
    assert res2["updated"]["PUSH2_ETF_SHARE"] == 1
    sz2 = macro2.read_table("fund_share", "159919.SZ")
    assert sz2 is not None
    assert sz2.to_dicts()[-1]["fd_share"] == 2_135_631.6676






