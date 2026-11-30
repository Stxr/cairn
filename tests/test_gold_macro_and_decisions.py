"""Offline unit tests for Gold Macro All-Weather, FRED/FOMC refresher, Gemini Decisions API, and Jin10 Gold Radar."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from cairn.backtest.engine import BacktestEngine
from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import MacroDataStore
from cairn.data.us_macro_free import (
    extract_fomc_statement_text,
    parse_fed_monetary_rss,
    parse_fred_csv,
    refresh_us_macro_free,
)
from cairn.service.ai_service import AiService, GeminiProvider
from cairn.service.auth_service import AuthService
from cairn.service.gold_radar_service import (
    GoldRadarService,
    compute_cross_asset_metrics,
    parse_decision_answers,
)
from cairn.strategy import STRATEGY_REGISTRY, create_strategy
from cairn.web.app import create_app


def _make_daily_bars(symbol: str, market: Market, closes: list[float], start: str = "2024-01-02") -> list[Bar]:
    d0 = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    bars: list[Bar] = []
    cur = d0
    for c in closes:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        bars.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.DAY,
                timestamp=cur,
                open=c * 0.999,
                high=c * 1.008,
                low=c * 0.992,
                close=c,
                volume=100_000,
                raw_volume=100_000,
                turnover=c * 100_000,
                session="Intraday",
            )
        )
        cur += timedelta(days=1)
    return bars


def _seed_macro_tables(macro: MacroDataStore, dates_iso: list[str]) -> None:
    tycr_rows = []
    trycr_rows = []
    tbr_rows = []
    dff_rows = []
    t5_rows = []
    for idx, d_iso in enumerate(dates_iso):
        d8 = d_iso.replace("-", "")
        # Regime switch at idx=90: rates spike sharply & curve bear-flattens
        if idx < 90:
            y2 = 4.00
            y10 = 4.30
            r10 = 1.80
            w4 = 4.20
            w52 = 4.10  # inverted/dovish: slope = -0.10 <= 0.35
            dff = 4.25
            t5 = 2.20
        else:
            y2 = 4.90   # +0.90 shock!
            y10 = 4.80  # curve bear-flattened by -0.40!
            r10 = 2.50
            w4 = 4.25
            w52 = 5.05  # hawkish slope = +0.80 > 0.35
            dff = 4.25
            t5 = 2.65   # +0.45 inflation shock!
        tycr_rows.append({"date": d8, "y2": y2, "y10": y10})
        trycr_rows.append({"date": d8, "y10": r10})
        tbr_rows.append({"date": d8, "w4_ce": w4, "w52_ce": w52})
        dff_rows.append({"date": d8, "value": dff})
        t5_rows.append({"date": d8, "value": t5})

    macro.upsert_rows("macro", "US_TYCR", tycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TRYCR", trycr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_TBR", tbr_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_FRED_DFF", dff_rows, unique_cols=["date"], sort_col="date")
    macro.upsert_rows("macro", "US_FRED_T5YIFR", t5_rows, unique_cols=["date"], sort_col="date")


def test_fred_and_fomc_parsers_and_dual_source_fallback(tmp_path: Path) -> None:
    csv_raw = "observation_date,DFF\n2013-12-31,0.09\n2026-11-25,3.88\n2026-11-26,.\n2026-11-27,3.90\n"
    parsed = parse_fred_csv(csv_raw, min_date="2014-01-01")
    assert parsed == [{"date": "20261125", "value": 3.88}, {"date": "20261127", "value": 3.90}]

    rss_xml = """<?xml version="1.0"?>
    <rss><channel>
      <item>
        <title>Federal Reserve issues FOMC statement</title>
        <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm</link>
      </item>
      <item>
        <title>Unrelated enforcement action</title>
        <link>https://www.federalreserve.gov/newsevents/pressreleases/enf20261028a.htm</link>
      </item>
    </channel></rss>"""
    assert parse_fed_monetary_rss(rss_xml) == [
        ("2026-10-28", "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm")
    ]

    fomc_html = (
        '<div id="article"><p>For release at 2:00 p.m. EDT</p>'
        "<p>Recent indicators suggest that economic activity has continued to expand at a solid pace.</p>"
        "<p>The Committee decided to lower the target range for the federal funds rate by 1/2 percentage point.</p>"
        '<div id="lastUpdate"></div>'
    )
    txt = extract_fomc_statement_text(fomc_html)
    assert "lower the target range" in txt
    assert "For release at" not in txt

    # Mock FRED HTTP transport & verify non-destructive Treasury fallback append
    macro = MacroDataStore(tmp_path)
    macro.upsert_rows(
        "macro",
        "US_TYCR",
        [{"date": "20261125", "y2": 4.50, "y10": 4.80, "y30": 5.00}],
        unique_cols=["date"],
        sort_col="date",
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        sid = request.url.params.get("id", "")
        csv_body = f"observation_date,{sid}\n2026-11-25,9.99\n2026-11-27,4.70\n"
        return httpx.Response(200, text=csv_body)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_client:
        res = refresh_us_macro_free(
            macro,
            series=("DFF", "T5YIFR"),
            refresh_treasury_fallback=True,
            client=mock_client,
        )

    assert res["errors"] == {}
    assert res["updated"]["DFF"] == 2
    assert res["treasury_fallback_added"]["US_TYCR"] == 1
    tycr = macro.read_table("macro", "US_TYCR").sort("date").to_dicts()
    # Existing 20261125 Tushare row MUST NOT be overwritten by FRED 9.99; 20261127 appended cleanly
    assert tycr[0]["date"] == "20261125" and tycr[0]["y2"] == 4.50 and tycr[0]["y30"] == 5.00
    assert tycr[1]["date"] == "20261127" and tycr[1]["y2"] == 4.70


def test_gold_macro_all_weather_strategy_and_decision_overlay(tmp_path: Path) -> None:
    assert "gold_macro_all_weather" in STRATEGY_REGISTRY

    # Construct 140 trading days: bullish uptrend first 90 bars, sharp selloff last 50 bars
    closes = [200.0 + i * 0.5 for i in range(90)] + [245.0 - (i - 90) * 1.4 for i in range(90, 140)]
    bars = _make_daily_bars("GLD.US", Market.US, closes)
    dates_iso = [b.timestamp.strftime("%Y-%m-%d") for b in bars]

    macro = MacroDataStore(tmp_path)
    _seed_macro_tables(macro, dates_iso)

    # Seed a hawkish Gemini Decision 1 event right at bar 85 (before macro turns!)
    hawk_date = dates_iso[85]
    macro.upsert_rows(
        "macro",
        "US_GOLD_DECISIONS",
        [
            {
                "date": dates_iso[65],
                "source": "fomc",
                "event_id": f"fomc:{dates_iso[65]}",
                "hawk_dove_score": 3.5,
                "marginal_shift_score": 3.6,
                "is_dovish_for_gold": 0.92,
                "rate_hike_risk": 0.05,
                "easing_signal": 0.90,
                "inflation_alarm": 0.05,
                "turned_more_dovish": 0.88,
                "turned_more_hawkish": 0.02,
                "geopolitical_tail_risk": 0.0,
            },
            {
                "date": hawk_date,
                "source": "fomc",
                "event_id": f"fomc:{hawk_date}",
                "hawk_dove_score": 0.8,
                "marginal_shift_score": 0.9,
                "is_dovish_for_gold": 0.10,
                "rate_hike_risk": 0.85,
                "easing_signal": 0.03,
                "inflation_alarm": 0.80,
                "turned_more_dovish": 0.02,
                "turned_more_hawkish": 0.91,
                "geopolitical_tail_risk": 0.0,
            },
        ],
        unique_cols=["date", "source"],
        sort_col="date",
    )

    bundle = macro.get_gold_macro_bundle()
    assert bundle["y2_minus_dff_by_date"]
    assert bundle["dt5yifr_60d_by_date"]
    assert hawk_date in bundle["decisions_by_date"]

    # Run WITH Decision Overlay vs WITHOUT Decision Overlay
    strat_with_dec = create_strategy(
        "gold_macro_all_weather",
        params={"trend_ma_period": 20, "vol_cap_pct": 24.0, "decision_overlay_pct": 20.0, "rebalance_days": 5},
    )
    strat_no_dec = create_strategy(
        "gold_macro_all_weather",
        params={"trend_ma_period": 20, "vol_cap_pct": 24.0, "decision_overlay_pct": 0.0, "rebalance_days": 5},
    )
    res_dec = BacktestEngine(initial_capital=100_000.0).run(
        "GLD.US",
        Period.DAY,
        bars,
        strat_with_dec,
        record_indicators=True,
        initial_state={"gold_macro_all_weather": bundle},
    )
    res_base = BacktestEngine(initial_capital=100_000.0).run(
        "GLD.US",
        Period.DAY,
        bars,
        strat_no_dec,
        record_indicators=False,
        initial_state={"gold_macro_all_weather": bundle},
    )

    assert len(res_dec.fills) >= 2
    assert any("Decision转鹰" in f.reason for f in res_dec.fills)
    # Hawkish early warning at bar 85 reduces exposure right before the bar-90 selloff
    assert res_dec.max_drawdown_pct <= res_base.max_drawdown_pct
    assert "TARGET_WEIGHT_PCT" in res_dec.indicator_series
    assert "DECISION_SCORE" in res_dec.indicator_series

    # Graceful offline fallback: strategy works with ONLY `us_macro_all_weather` (no FRED / no Decisions)
    us_only_bundle = macro.get_us_macro_bundle()
    res_fallback = BacktestEngine(initial_capital=100_000.0).run(
        "GLD.US",
        Period.DAY,
        bars,
        create_strategy("gold_macro_all_weather", params={"trend_ma_period": 20}),
        initial_state={"us_macro_all_weather": us_only_bundle},
    )
    assert len(res_fallback.fills) >= 1


def test_cross_asset_metrics_and_gold_radar_web_endpoints(tmp_path: Path) -> None:
    metrics = compute_cross_asset_metrics(
        [
            {"code": "XAUUSD", "close": 3300.0, "ups_percent": 0.8},
            {"code": "XAGUSD", "close": 33.0, "ups_percent": 1.2},
            {"code": "COPPER", "close": 4.29, "ups_percent": 0.5},
            {"code": "USOIL", "close": 70.0, "ups_percent": -0.4},
            {"code": "EURUSD", "close": 1.08, "ups_percent": -0.5},
            {"code": "USDJPY", "close": 152.0, "ups_percent": 0.6},
            {"code": "GBPUSD", "close": 1.26, "ups_percent": -0.3},
            {"code": "USDCAD", "close": 1.40, "ups_percent": 0.2},
            {"code": "USDCHF", "close": 0.88, "ups_percent": 0.1},
            {"code": "USDCNH", "close": 7.25, "ups_percent": 0.15},
        ]
    )
    assert metrics["gold_silver_ratio"] == 100.0
    assert metrics["copper_gold_ratio_x1000"] == 1.3
    # EUR/GBP fell and JPY/CAD/CHF rose -> synthetic USD strengthened (>0)
    assert metrics["synth_dxy_change_pct"] is not None and metrics["synth_dxy_change_pct"] > 0.3

    parsed_dec = parse_decision_answers(
        {
            "answers": {
                "hawk_dove_score": {"score": 3.45},
                "is_dovish_for_gold": {"noul": 0.89},
                "rate_hike_risk": {"noul": 0.05},
                "easing_signal": {"noul": 0.82},
                "turned_more_dovish": {"noul": 0.77},
                "turned_more_hawkish": {"noul": 0.04},
                "geopolitical_tail_risk": {"noul": 0.12},
            },
            "usage": {"total_input_tokens": 512, "total_output_tokens": 0},
        },
        date_iso="2026-12-01",
        source="jin10_radar",
        event_id="jin10:2026-12-01",
    )
    assert parsed_dec["hawk_dove_score"] == 3.45
    assert parsed_dec["output_tokens"] == 0

    # End-to-end FastAPI test for `POST /api/backtest/run` with `gold_macro_all_weather` & `GET /api/macro/gold/radar`
    cfg = CairnSettings(cairn_data_dir=tmp_path / "data", cairn_reports_dir=tmp_path / "reports")
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    macro = MacroDataStore(cfg.cairn_data_dir, market_store=store)

    closes = [200.0 + i * 0.4 for i in range(100)]
    bars = _make_daily_bars("GLD.US", Market.US, closes)
    store.save_bars(bars)
    _seed_macro_tables(macro, [b.timestamp.strftime("%Y-%m-%d") for b in bars])

    app = create_app(settings=cfg, state_db=db, store=store)
    client = TestClient(app)

    bt_resp = client.post(
        "/api/backtest/run",
        json={"symbol": "GLD.US", "period": "day", "strategy_type": "gold_macro_all_weather"},
    )
    assert bt_resp.status_code == 200, bt_resp.text
    bt_body = bt_resp.json()
    assert bt_body["summary"]["strategy_name"] == "gold_macro_all_weather"

    radar_resp = client.get("/api/macro/gold/radar", params={"symbol": "GLD.US"})
    assert radar_resp.status_code == 200, radar_resp.text
    radar_body = radar_resp.json()
    assert radar_body["strategy_snapshot"]["ok"] is True
    assert radar_body["strategy_snapshot"]["symbol"] == "GLD.US"


def test_gold_radar_service_with_mocked_jin10_and_decisions(tmp_path: Path) -> None:
    cfg = CairnSettings(
        cairn_data_dir=tmp_path / "data",
        cairn_reports_dir=tmp_path / "reports",
        gemini_api_key="test-key",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    macro = MacroDataStore(cfg.cairn_data_dir, market_store=store)
    auth = AuthService(settings=cfg, state_db=db, store=store)

    class _FakeGemini(GeminiProvider):
        async def decide_async(self, input_text: str, questions: dict[str, dict[str, Any]], *, model: str = "gemini-decision-1") -> dict[str, Any]:
            assert "CPI" in input_text or "美联储" in input_text
            return {
                "answers": {
                    "hawk_dove_score": {"score": 3.2},
                    "is_dovish_for_gold": {"noul": 0.84},
                    "rate_hike_risk": {"noul": 0.08},
                    "easing_signal": {"noul": 0.78},
                    "turned_more_dovish": {"noul": 0.72},
                    "turned_more_hawkish": {"noul": 0.05},
                    "geopolitical_tail_risk": {"noul": 0.20},
                },
                "usage": {"total_input_tokens": 420, "total_output_tokens": 0},
            }

    class _FakeJin10:
        def is_ready(self) -> bool:
            return True

        async def get_calendar(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "items": [
                    {
                        "pub_time": "2026-12-01 21:30",
                        "star": 5,
                        "title": "美国11月CPI年率",
                        "previous": "2.9%",
                        "consensus": "2.9%",
                        "actual": "2.6%",
                        "affect_txt": "利多金银",
                        "is_upcoming": False,
                    }
                ]
            }

        async def search_flash(self, keyword: str, **kwargs: Any) -> dict[str, Any]:
            return {"items": [{"time": "2026-12-01 21:35:00", "content": f"快讯：{keyword}官员释放鸽派信号"}]}

        async def get_quotes_batch(self, codes: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {"code": "XAUUSD", "close": 3350.0, "ups_percent": 1.1},
                {"code": "XAGUSD", "close": 34.0, "ups_percent": 1.5},
            ]

    ai_svc = AiService(provider=_FakeGemini(settings_getter=lambda: auth.settings), auth_service=auth)
    radar = GoldRadarService(store=store, macro_store=macro, ai_service=ai_svc, jin10_service=_FakeJin10())  # type: ignore[arg-type]
    out = asyncio.run(radar.scan_live_radar(symbol="GLD.US", archive_jin10_decision=True))

    assert out["live_decision"] is not None
    assert out["live_decision"]["hawk_dove_score"] == 3.2
    assert out["jin10"]["cross_asset"]["gold_silver_ratio"] == 98.53
    # Verify Jin10 radar archive was persisted atomically to Parquet
    archived = macro.read_table("macro", "JIN10_GOLD_RADAR")
    assert archived is not None and archived.height == 1


def test_macro_signal_service_dispatches_gold_buy_and_sell_to_feishu_and_weixin(tmp_path: Path) -> None:
    """Verify MacroSignalService scans DB-configured `gold_macro_all_weather` and routes BUY/SELL to feishu+weixin."""
    from cairn.service.data_sync_service import DataSyncService
    from cairn.service.macro_signal_service import MacroSignalService
    from cairn.service.runtime_manager import RuntimeManager

    cfg = CairnSettings(cairn_data_dir=tmp_path / "data", cairn_reports_dir=tmp_path / "reports")
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    macro = MacroDataStore(cfg.cairn_data_dir, market_store=store)
    auth = AuthService(settings=cfg, state_db=db, store=store)
    rm = RuntimeManager(
        auth_service=auth,
        state_db=db,
        store=store,
        universe_path=cfg.universe_file,
        strategies_path=cfg.strategies_file,
    )
    sync_svc = DataSyncService(auth_service=auth, state_db=db, store=store, universe_path=cfg.universe_file)

    # Register `gold_macro_gld_d1` in SQLite monitor_strategies targeting feishu + weixin (both BUY and SELL)
    rm.upsert_monitor_strategy(
        name="gold_macro_gld_d1",
        strategy_type="gold_macro_all_weather",
        symbols=["GLD.US"],
        period="day",
        params={"trend_ma_period": 20, "rebalance_days": 1, "vol_cap_pct": 0.0, "decision_overlay_pct": 20.0},
        channels=["feishu", "weixin"],
        buy_only=False,
        enabled=True,
    )

    # 91 bars: idx 0..89 bullish (weight=100%), idx 90 sharp rate hike -> SELL signal on latest bar!
    closes = [200.0 + i * 0.5 for i in range(90)] + [180.0]
    bars = _make_daily_bars("GLD.US", Market.US, closes)
    store.save_bars(bars)
    _seed_macro_tables(macro, [b.timestamp.strftime("%Y-%m-%d") for b in bars])

    dispatched_msgs: list[Any] = []

    class _FakeDispatcher:
        async def dispatch_message(self, msg: Any, *, force: bool = False) -> dict[str, bool]:
            dispatched_msgs.append(msg)
            return {"feishu": True, "weixin": True}

    rm.build_dispatcher = lambda: _FakeDispatcher()  # type: ignore[method-assign]
    svc = MacroSignalService(
        runtime_manager=rm,
        data_sync_service=sync_svc,
        state_db=db,
        store=store,
        macro_store=macro,
    )

    # First scan triggers SELL on bar 90 -> dispatches to feishu + weixin
    rep1 = asyncio.run(
        svc.run_scan(markets=["US"], sync_data=False, refresh_macro=False, notify=True)
    )
    assert rep1["sent_count"] == 1
    assert len(dispatched_msgs) == 1
    assert dispatched_msgs[0].target_channels == ["feishu", "weixin"]
    assert dispatched_msgs[0].signal.symbol == "GLD.US"
    assert dispatched_msgs[0].signal.strategy == "gold_macro_all_weather"
    assert dispatched_msgs[0].signal.side.value == "SELL"

    # Second scan on the same day is deduplicated (0 duplicate notifications)
    rep2 = asyncio.run(
        svc.run_scan(markets=["US"], sync_data=False, refresh_macro=False, notify=True)
    )
    assert rep2["sent_count"] == 0
    assert rep2["results"][0]["skipped_reason"] == "already_dispatched_today"

