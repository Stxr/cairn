"""Deterministic offline FastAPI fixture server for Playwright E2E and Schemathesis tests.

Spins up an isolated temporary CAIRN_HOME with seeded multi-market Parquet bars,
SQLite metadata, and mocked external market/news HTTP transports so E2E tests
never touch ~/.cairn, never consume Longbridge quota, and never flake on external WAFs.
"""

from __future__ import annotations

import argparse
import atexit
import math
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period, SecurityStatic, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import MacroDataStore
from cairn.service.global_market_service import GlobalMarketService
from cairn.web.app import create_app


class _OfflineNewsService:
    """Zero-network stub for NewsService used by the offline E2E fixture server."""

    async def get_market_temperatures(
        self,
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        return {
            "HK": {"market": "HK", "temperature": 54.0, "valuation": 48.0, "sentiment": 58.0, "description": "中性偏暖"},
            "US": {"market": "US", "temperature": 62.0, "valuation": 65.0, "sentiment": 60.0, "description": "偏热"},
            "CN": {"market": "CN", "temperature": 46.0, "valuation": 42.0, "sentiment": 50.0, "description": "温和修复"},
        }

    async def get_market_temperature_history(
        self,
        market: Any,
        *,
        as_of: str | None = None,
        days: int = 365,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        base = datetime(2026, 11, 27, tzinfo=timezone.utc)
        pts = []
        for i in range(min(days, 60), 0, -1):
            d = (base - timedelta(days=i)).strftime("%Y-%m-%d")
            val = int(round(50.0 + 10.0 * math.sin(i / 7.0)))
            pts.append(
                {
                    "date": d,
                    "temperature": val,
                    "valuation": max(0, val - 3),
                    "sentiment": min(100, val + 2),
                    "description": "中性偏暖",
                }
            )
        return pts

    async def get_news(
        self,
        symbol: str = "700.HK",
        *,
        limit: int = 20,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        now = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc).isoformat()
        return [
            {
                "id": "e2e-news-1",
                "title": f"{symbol} 离线 E2E 测试快讯：多市场基准指数平稳运行",
                "description": "用于 Playwright E2E 与契约测试的确定性离线资讯样本。",
                "published_at": now,
                "url": "",
                "comments_count": 3,
                "likes_count": 12,
                "shares_count": 2,
            }
        ][: max(1, min(limit, 20))]

    async def get_symbol_intel(
        self,
        symbol: str,
        *,
        limit: int = 30,
        include_topics: bool = True,
        include_temps: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        sym = symbol.upper().strip()
        market = Market.from_symbol(sym)
        news_items = await self.get_news(sym, limit=limit, force_refresh=force_refresh)
        temps = await self.get_market_temperatures(force_refresh=force_refresh) if include_temps else {}
        return {
            "symbol": sym,
            "market": market.value,
            "fetched_at": datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc).isoformat(),
            "news_count": len(news_items),
            "topics_count": 0,
            "news": news_items,
            "topics": [],
            "market_temperatures": temps,
        }

    def reset_clients(self) -> None:
        return None


def _make_daily_bars(symbol: str, *, base_price: float, count: int = 180) -> list[Bar]:
    market = Market.from_symbol(symbol)
    start = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    cur = start
    idx = 0
    while len(bars) < count:
        if cur.weekday() < 5:
            wave = base_price * (1.0 + 0.08 * math.sin(idx / 11.0) + 0.0008 * idx)
            open_p = round(wave * 0.996, 3)
            close_p = round(wave * (1.0 + 0.006 * math.cos(idx / 5.0)), 3)
            high_p = round(max(open_p, close_p) * 1.012, 3)
            low_p = round(min(open_p, close_p) * 0.988, 3)
            vol = 120_000 + (idx % 9) * 15_000
            bars.append(
                Bar(
                    symbol=symbol,
                    market=market,
                    period=Period.DAY,
                    timestamp=cur,
                    open=open_p,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    volume=vol,
                    raw_volume=vol,
                    turnover=round(close_p * vol, 2),
                )
            )
            idx += 1
        cur += timedelta(days=1)
    return bars


def _make_minute_bars(symbol: str, *, base_price: float, count: int = 180) -> list[Bar]:
    market = Market.from_symbol(symbol)
    start = datetime(2026, 11, 26, 1, 30, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for i in range(count):
        ts = start + timedelta(minutes=i)
        wave = base_price + base_price * 0.02 * math.sin(i / 8.0) + (base_price * 0.0001) * i
        open_p = round(wave * 0.999, 3)
        close_p = round(wave * (1.0 + 0.001 * math.cos(i / 5.0)), 3)
        high_p = round(max(open_p, close_p) * 1.003, 3)
        low_p = round(min(open_p, close_p) * 0.997, 3)
        vol = 10_000 + (i % 7) * 2_000
        bars.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.MIN_1,
                timestamp=ts,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol,
                raw_volume=vol,
                turnover=round(close_p * vol, 2),
            )
        )
    return bars


def _mock_global_http_handler(request: httpx.Request) -> httpx.Response:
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
                        {"x": 1794614400000.0, "y": 44.2, "rating": "fear"},
                        {"x": 1794700800000.0, "y": 48.5, "rating": "neutral"},
                        {"x": 1795737600000.0, "y": 56.4, "rating": "greed"},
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
        if rpt == "RPT_ECONOMY_CPI":
            return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_SEQUENTIAL": 0.0}]}})
        if rpt == "RPT_ECONOMY_PPI":
            return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASE_SAME": 1.2}]}})
        if rpt == "RPT_ECONOMY_CURRENCY_SUPPLY":
            return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "BASIC_CURRENCY_SAME": 7.1, "CURRENCY_SAME": 4.4}]}})
        if rpt == "RPT_ECONOMY_PMI":
            return httpx.Response(200, json={"result": {"data": [{"REPORT_DATE": "2026-10-01 00:00:00", "MAKE_INDEX": 50.3, "NMAKE_INDEX": 51.1}]}})
        return httpx.Response(
            200,
            json={
                "result": {
                    "data": [
                        {"REPORT_DATE": "2026-10-01 00:00:00", "VALUE": 2.6},
                        {"REPORT_DATE": "2026-09-01 00:00:00", "VALUE": 2.5},
                        {"REPORT_DATE": "2026-08-01 00:00:00", "VALUE": 2.4},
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
                        {"f13": 1, "f12": "000001", "f14": "上证指数", "f2": 3606.49, "f3": 1.73, "f4": 61.3, "f15": 3610.72, "f16": 3547.41, "f17": 3552.38, "f18": 3545.19},
                        {"f13": 0, "f12": "399006", "f14": "创业板指", "f2": 2380.12, "f3": 2.15, "f4": 50.1, "f15": 2390.0, "f16": 2330.0, "f17": 2340.0, "f18": 2330.02},
                        {"f13": 1, "f12": "000300", "f14": "沪深300", "f2": 4120.5, "f3": 1.42, "f4": 57.7, "f15": 4135.0, "f16": 4065.0, "f17": 4070.0, "f18": 4062.8},
                        {"f13": 100, "f12": "HSI", "f14": "恒生指数", "f2": 21850.0, "f3": 1.12, "f4": 242.0, "f15": 21920.0, "f16": 21610.0, "f17": 21650.0, "f18": 21608.0},
                        {"f13": 100, "f12": "SPX", "f14": "标普500", "f2": 5985.2, "f3": 0.68, "f4": 40.4, "f15": 5995.0, "f16": 5940.0, "f17": 5950.0, "f18": 5944.8},
                        {"f13": 122, "f12": "XAU", "f14": "黄金/美元", "f2": 3665.02, "f3": 1.75, "f4": 63.1, "f15": 3670.0, "f16": 3600.0, "f17": 3602.0, "f18": 3601.92},
                        {"f13": 122, "f12": "XAG", "f14": "白银/美元", "f2": 43.9, "f3": 2.68, "f4": 1.15, "f15": 44.1, "f16": 42.5, "f17": 42.75, "f18": 42.75},
                        {"f13": 133, "f12": "USDCNH", "f14": "离岸人民币", "f2": 7.1551, "f3": -0.09, "f4": -0.006, "f15": 7.17, "f16": 7.15, "f17": 7.161, "f18": 7.1611},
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
                klines = [f"2026-10-{d:02d},40.0,41.0,42.0,39.5,1000,41000" for d in range(1, 29)] + [
                    f"2026-11-{d:02d},41.0,42.5,43.2,40.5,1200,51000" for d in range(1, 28)
                ]
            elif secid == "171.US10Y":
                klines = [f"2026-11-{d:02d},4.2,4.25,4.3,4.15,100,425" for d in range(1, 28)]
            elif secid == "171.CN10Y":
                klines = [f"2026-11-{d:02d},1.82,1.85,1.88,1.80,100,185" for d in range(1, 28)]
            else:
                klines = [
                    f"2026-10-{d:02d},{3450 + d},{3460 + d},{3470 + d},{3445 + d},10000,34600000"
                    for d in range(1, 29)
                ] + [
                    f"2026-11-{d:02d},{3520 + d * 2},{3530 + d * 2},{3542 + d * 2},{3510 + d * 2},12000,42000000"
                    for d in range(1, 28)
                ]
        elif klt == "60":
            klines = [
                f"2026-11-27 {9 + i:02d}:30,{3580 + i * 2},{3585 + i * 2},{3592 + i * 2},{3578 + i * 2},2000,7160000"
                for i in range(6)
            ]
        else:
            klines = [
                f"2026-11-27 09:{30 + i:02d},{3590 + i * 0.5},{3591 + i * 0.5},{3592 + i * 0.5},{3589 + i * 0.5},800,2872000"
                for i in range(20)
            ]
        return httpx.Response(200, json={"data": {"klines": klines}})
    return httpx.Response(404)


def build_fixture_app(tmp_dir: Path):
    """Build a fully seeded, zero-network Cairn FastAPI app for E2E & fuzz testing."""
    repo_root = Path(__file__).resolve().parents[1]
    settings = CairnSettings(
        CAIRN_HOME=tmp_dir,
        CAIRN_DATA_DIR=tmp_dir / "data",
        CAIRN_REPORTS_DIR=tmp_dir / "reports",
        CAIRN_FEISHU_APP_SECRET="e2e_secret_must_never_leak",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)

    seeded_symbols: list[tuple[str, str, str, int, float]] = [
        ("399006.SZ", "创业板指", "CNY", 100, 2350.0),
        ("000001.SH", "上证指数", "CNY", 100, 3550.0),
        ("000300.SH", "沪深300", "CNY", 100, 4050.0),
        ("510300.SH", "沪深300ETF", "CNY", 100, 4.12),
        ("159915.SZ", "创业板ETF", "CNY", 100, 2.31),
        ("600519.SH", "贵州茅台", "CNY", 100, 1620.0),
        ("700.HK", "腾讯控股", "HKD", 100, 410.0),
        ("HSI.HK", "恒生指数", "HKD", 100, 21500.0),
        ("AAPL.US", "Apple Inc.", "USD", 1, 225.0),
    ]
    for sym, name_zh, currency, lot_size, base_price in seeded_symbols:
        daily = _make_daily_bars(sym, base_price=base_price, count=180)
        mins = _make_minute_bars(sym, base_price=base_price, count=180)
        store.save_bars(daily)
        store.save_bars(mins)
        state_db.upsert_static(
            SecurityStatic(
                symbol=sym,
                market=Market.from_symbol(sym),
                name_zh=name_zh,
                currency=currency,
                lot_size=lot_size,
            )
        )

    state_db.record_symbol_query("700.HK", budget=380)
    state_db.set_favorites(["SZZS", "SPX", "XAU"], scope="global_markets")

    # Seed minimal macro tables so default macro strategies & /api/macro/csi300-etf-ratio work offline
    macro = MacroDataStore(settings.cairn_data_dir, market_store=store)
    cn_m_rows, sf_rows = [], []
    for k in range(36):
        y = 2024 + (k // 12)
        m = (k % 12) + 1
        ym = f"{y:04d}{m:02d}"
        cn_m_rows.append({"month": ym, "m1_yoy": 2.0 + 0.15 * k, "m2_yoy": 8.0})
        sf_rows.append({"month": ym, "inc_month": 20000.0 + 400.0 * k})
    macro.upsert_rows("macro", "CN_M", cn_m_rows, unique_cols=["month"], sort_col="month")
    macro.upsert_rows("macro", "SF_MONTH", sf_rows, unique_cols=["month"], sort_col="month")

    cn10y_rows, idx_b, f_n, f_s = [], [], [], []
    base_d = datetime(2026, 3, 2, tzinfo=timezone.utc)
    for i in range(260):
        d8 = (base_d + timedelta(days=i)).strftime("%Y%m%d")
        px = round(4.0 + 0.002 * i, 4)
        cn10y_rows.append({"trade_date": d8, "curve_term": "10.0000", "yield": "1.75"})
        idx_b.append({"ts_code": "000300.SH", "trade_date": d8, "float_mv": 4e13, "total_mv": 5e13, "pe_ttm": 13.0, "pb": 1.3})
        f_n.append({"ts_code": "510300.SH", "nav_date": d8, "unit_nav": px, "adj_nav": px})
        f_s.append({"ts_code": "510300.SH", "trade_date": d8, "fd_share": 8e6})
    macro.upsert_rows("macro", "CN10Y", cn10y_rows, unique_cols=["trade_date"])
    macro.upsert_rows("index_dailybasic", "000300.SH", idx_b, unique_cols=["ts_code", "trade_date"])
    macro.upsert_rows("fund_nav", "510300.SH", f_n, unique_cols=["ts_code", "nav_date"], sort_col="nav_date")
    macro.upsert_rows("fund_share", "510300.SH", f_s, unique_cols=["ts_code", "trade_date"])
    state_db.log_signal(
        Signal(
            signal_id="sig-e2e-1",
            strategy="ema_cross",
            symbol="700.HK",
            market=Market.HK,
            period=Period.DAY,
            side=SignalSide.BUY,
            price=412.5,
            timestamp=datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc),
            reason="E2E 合成金叉测试信号",
            indicators={"ema_9": 411.8, "ema_21": 408.2},
        )
    )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_global_http_handler))
    global_svc = GlobalMarketService(http_client=mock_client)

    return create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=repo_root / "config" / "universe.yaml",
        strategies_path=repo_root / "config" / "strategies.yaml",
        dist_dir=repo_root / "web" / "dist",
        global_market_service=global_svc,
        news_service=_OfflineNewsService(),  # type: ignore[arg-type]
        auto_start_monitor=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated Cairn E2E fixture web server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18787)
    args = parser.parse_args()

    tmp_dir = Path(tempfile.mkdtemp(prefix="cairn-e2e-"))
    atexit.register(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

    app = build_fixture_app(tmp_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
