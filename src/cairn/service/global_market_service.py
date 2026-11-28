"""Zero-quota global market snapshot, historical timeline, and multi-period K-line service.

Fetches real-time quotes and daily/hourly/minute K-lines for CN/HK/US/APAC/EU indices,
precious metals & commodities (Gold, Silver, Crude Oil, Copper), FX rates (USD/CNH, DXY,
USD/HKD, USD/JPY, EUR/USD), treasury yields (US10Y, CN10Y), VIX proxy, and Bitcoin ETF
using public zero-auth HTTP market feeds — consuming zero Longbridge monthly quota.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from cairn.core.models import Bar, Market, Period
from cairn.data.ops_log import OpsLogDatabase
from cairn.strategy.indicators import compute_common_indicators

EASTMONEY_QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
CNN_FNG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CRYPTO_FNG_URL = "https://api.alternative.me/fng/?limit=2"
DEFAULT_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _translate_fng_rating(raw: str) -> str:
    low = raw.strip().lower()
    if "extreme fear" in low:
        return "极度恐慌"
    if "fear" in low:
        return "恐慌"
    if "extreme greed" in low:
        return "极度贪婪"
    if "greed" in low:
        return "贪婪"
    return "中性"


@dataclass(frozen=True)
class GlobalAssetSpec:
    id: str
    secid: str
    name: str
    code: str
    group: str  # cn | hk | us | apac_eu | commodities | fx_macro
    unit: str = ""
    decimals: int = 2
    research_symbol: str | None = None  # Optional Longbridge symbol for Research/Backtest handoff
    market: Market = Market.US


GLOBAL_MARKET_GROUPS: tuple[dict[str, str], ...] = (
    {"id": "cn", "title": "中国 A 股", "subtitle": "沪深主板 · 创业板 · 科创板"},
    {"id": "hk", "title": "香港市场", "subtitle": "恒生系列核心指数"},
    {"id": "us", "title": "美国市场", "subtitle": "标普 · 纳指 · 道指 · 罗素"},
    {"id": "apac_eu", "title": "亚太与欧洲", "subtitle": "日韩台 · 德英核心股指"},
    {"id": "commodities", "title": "贵金属与大宗", "subtitle": "黄金 · 白银 · 原油 · 铜"},
    {"id": "fx_macro", "title": "汇率与宏观锚", "subtitle": "人民币 · 美元 · 美债收益率 · 恐慌 · BTC"},
)

GLOBAL_MARKET_ASSETS: tuple[GlobalAssetSpec, ...] = (
    # CN
    GlobalAssetSpec("SZZS", "1.000001", "上证指数", "000001.SH", "cn", "", 2, "000001.SH", Market.CN),
    GlobalAssetSpec("SZCZ", "0.399001", "深证成指", "399001.SZ", "cn", "", 2, "399001.SZ", Market.CN),
    GlobalAssetSpec("CYBZ", "0.399006", "创业板指", "399006.SZ", "cn", "", 2, "399006.SZ", Market.CN),
    GlobalAssetSpec("HS300", "1.000300", "沪深300", "000300.SH", "cn", "", 2, "000300.SH", Market.CN),
    GlobalAssetSpec("KC50", "1.000688", "科创50", "000688.SH", "cn", "", 2, "000688.SH", Market.CN),
    GlobalAssetSpec("ZZ500", "1.000905", "中证500", "000905.SH", "cn", "", 2, "000905.SH", Market.CN),
    # HK
    GlobalAssetSpec("HSI", "100.HSI", "恒生指数", "HSI.HK", "hk", "", 2, "HSI.HK", Market.HK),
    GlobalAssetSpec("HSTECH", "124.HSTECH", "恒生科技", "HSTECH.HK", "hk", "", 2, "HSTECH.HK", Market.HK),
    GlobalAssetSpec("HSCEI", "100.HSCEI", "恒生国企", "HSCEI.HK", "hk", "", 2, "HSCEI.HK", Market.HK),
    # US
    GlobalAssetSpec("SPX", "100.SPX", "标普500", ".SPX.US", "us", "", 2, ".SPX.US", Market.US),
    GlobalAssetSpec("IXIC", "100.NDX", "纳斯达克综合", ".IXIC.US", "us", "", 2, ".IXIC.US", Market.US),
    GlobalAssetSpec("NDX100", "100.NDX100", "纳指100", ".NDX.US", "us", "", 2, ".NDX.US", Market.US),
    GlobalAssetSpec("DJI", "100.DJIA", "道琼斯指数", ".DJI.US", "us", "", 2, ".DJI.US", Market.US),
    GlobalAssetSpec("IWM", "107.IWM", "罗素2000 ETF", "IWM.US", "us", "USD", 2, "IWM.US", Market.US),
    # APAC & Europe
    GlobalAssetSpec("N225", "100.N225", "日经225", "N225", "apac_eu", "", 2, "EWJ.US", Market.US),
    GlobalAssetSpec("KOSPI", "100.KS11", "韩国KOSPI", "KOSPI", "apac_eu", "", 2, "EWY.US", Market.US),
    GlobalAssetSpec("TWII", "100.TWII", "台湾加权", "TWII", "apac_eu", "", 2, None, Market.US),
    GlobalAssetSpec("GDAXI", "100.GDAXI", "德国DAX30", "GDAXI", "apac_eu", "", 2, "EWG.US", Market.US),
    GlobalAssetSpec("FTSE", "100.FTSE", "英国富时100", "FTSE", "apac_eu", "", 2, "EWU.US", Market.US),
    # Commodities
    GlobalAssetSpec("XAU", "122.XAU", "伦敦金 (现货黄金)", "XAU/USD", "commodities", "USD/oz", 2, "GLD.US", Market.US),
    GlobalAssetSpec("GC", "101.GC00Y", "COMEX黄金主力", "GC00Y", "commodities", "USD/oz", 2, "518880.SH", Market.CN),
    GlobalAssetSpec("XAG", "122.XAG", "伦敦银 (现货白银)", "XAG/USD", "commodities", "USD/oz", 3, "SLV.US", Market.US),
    GlobalAssetSpec("CL", "102.CL00Y", "WTI原油", "CL00Y", "commodities", "USD/bbl", 2, "USO.US", Market.US),
    GlobalAssetSpec("BRENT", "112.B00Y", "布伦特原油", "B00Y", "commodities", "USD/bbl", 2, "USO.US", Market.US),
    GlobalAssetSpec("HG", "101.HG00Y", "COMEX铜 (铜博士)", "HG00Y", "commodities", "USD/lb", 3, None, Market.US),
    # FX & Macro Anchors
    GlobalAssetSpec("USDCNH", "133.USDCNH", "离岸人民币", "USD/CNH", "fx_macro", "", 4, None, Market.CN),
    GlobalAssetSpec("DXY", "100.UDI", "美元指数", "DXY", "fx_macro", "", 2, "UUP.US", Market.US),
    GlobalAssetSpec("USDHKD", "119.USDHKD", "美元兑港币", "USD/HKD", "fx_macro", "", 4, None, Market.HK),
    GlobalAssetSpec("USDJPY", "119.USDJPY", "美元兑日元", "USD/JPY", "fx_macro", "", 3, None, Market.US),
    GlobalAssetSpec("EURUSD", "119.EURUSD", "欧元兑美元", "EUR/USD", "fx_macro", "", 4, None, Market.US),
    GlobalAssetSpec("US10Y", "171.US10Y", "10年期美债收益率", "US10Y", "fx_macro", "%", 3, "TLT.US", Market.US),
    GlobalAssetSpec("CN10Y", "171.CN10Y", "10年期中债收益率", "CN10Y", "fx_macro", "%", 3, None, Market.CN),
    GlobalAssetSpec("VXX", "107.VXX", "恐慌波动率 (VXX)", "VXX", "fx_macro", "", 2, ".VIX.US", Market.US),
    GlobalAssetSpec("IBIT", "105.IBIT", "比特币 ETF (IBIT)", "IBIT.US", "fx_macro", "USD", 2, "IBIT.US", Market.US),
)

ASSETS_BY_ID: dict[str, GlobalAssetSpec] = {a.id: a for a in GLOBAL_MARKET_ASSETS}

KLINE_PERIOD_MAP: dict[str, tuple[int, Period, int]] = {
    # period_key -> (eastmoney klt, cairn Period, default bar limit)
    "day": (101, Period("day"), 360),
    "1h": (60, Period("1h"), 500),
    "5m": (5, Period("5m"), 360),
    "1m": (1, Period("1m"), 480),
}


def _safe_float(val: Any) -> float | None:
    if val is None or val == "-" or val == "":
        return None
    try:
        v = float(val)
        return v
    except (TypeError, ValueError):
        return None


def _parse_eastmoney_kline_rows(
    rows: list[str],
    spec: GlobalAssetSpec,
    period_enum: Period,
) -> list[Bar]:
    """Parse Eastmoney `f51,f52,f53,f54,f55,f56,f57` rows (time,open,close,high,low,vol,turnover)."""
    bars: list[Bar] = []
    for raw in rows:
        parts = raw.split(",")
        if len(parts) < 5:
            continue
        ts_str = parts[0].strip()
        try:
            if len(ts_str) == 10:
                dt_local = datetime.strptime(ts_str, "%Y-%m-%d").replace(hour=15, minute=0, tzinfo=SHANGHAI_TZ)
            else:
                dt_local = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI_TZ)
            dt_utc = dt_local.astimezone(timezone.utc)
        except ValueError:
            continue

        o = _safe_float(parts[1])
        c = _safe_float(parts[2])
        h = _safe_float(parts[3])
        l = _safe_float(parts[4])
        if o is None or c is None or h is None or l is None:
            continue
        vol = int(_safe_float(parts[5]) or 0) if len(parts) > 5 else 0
        turnover = float(_safe_float(parts[6]) or 0.0) if len(parts) > 6 else 0.0
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=period_enum,
                timestamp=dt_utc,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=max(0, vol),
                raw_volume=max(0, vol),
                turnover=max(0.0, turnover),
            )
        )
    return bars


class GlobalMarketService:
    """Fetches & caches global market quotes, 1-year daily timeline history, and multi-period K-lines."""

    def __init__(
        self,
        *,
        quote_ttl_seconds: float = 20.0,
        daily_history_ttl_seconds: float = 600.0,
        kline_ttl_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        ops_log: OpsLogDatabase | None = None,
    ) -> None:
        self._quote_ttl = quote_ttl_seconds
        self._daily_ttl = daily_history_ttl_seconds
        self._kline_ttl = kline_ttl_seconds
        self._external_client = http_client
        self._ops_log = ops_log

        self._quote_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._daily_cache: tuple[float, dict[str, list[dict[str, Any]]]] | None = None
        self._sentiment_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._kline_cache: dict[tuple[str, str], tuple[float, list[Bar]]] = {}
        self._daily_lock = asyncio.Lock()

    async def _fetch_sentiment_gauges(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Best-effort fetch of CNN US Fear & Greed and Crypto Fear & Greed (5-min TTL)."""
        now = time.monotonic()
        if not force_refresh and self._sentiment_cache and (now - self._sentiment_cache[0]) < 300.0:
            return self._sentiment_cache[1]

        client = self._external_client
        own_client = client is None
        if client is None:
            client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=5.0)

        gauges: list[dict[str, Any]] = []

        async def _get_cnn() -> dict[str, Any] | None:
            try:
                resp = await client.get(
                    CNN_FNG_URL,
                    headers={"User-Agent": DEFAULT_UA, "Referer": "https://edition.cnn.com/"},
                )
                resp.raise_for_status()
                fg = (resp.json() or {}).get("fear_and_greed") or {}
                score = _safe_float(fg.get("score"))
                if score is None:
                    return None
                prev_close = _safe_float(fg.get("previous_close"))
                prev_week = _safe_float(fg.get("previous_1_week"))
                rating = str(fg.get("rating") or "")
                sub_parts: list[str] = []
                if prev_close is not None:
                    sub_parts.append(f"昨收 {round(prev_close)}")
                if prev_week is not None:
                    sub_parts.append(f"1周前 {round(prev_week)}")
                return {
                    "id": "CNN_FNG",
                    "badge": "US",
                    "title": "CNN 美股恐慌与贪婪",
                    "score": round(score, 1),
                    "max_score": 100,
                    "status": _translate_fng_rating(rating),
                    "detail": " · ".join(sub_parts) if sub_parts else rating,
                }
            except Exception as exc:
                if self._ops_log is not None:
                    self._ops_log.safe_record_api_error(
                        source="cnn_fng",
                        endpoint=CNN_FNG_URL,
                        method="GET",
                        status_code=getattr(getattr(exc, "response", None), "status_code", None),
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                return None

        async def _get_crypto() -> dict[str, Any] | None:
            try:
                resp = await client.get(CRYPTO_FNG_URL)
                resp.raise_for_status()
                rows = (resp.json() or {}).get("data") or []
                if not rows:
                    return None
                cur = rows[0]
                score = _safe_float(cur.get("value"))
                if score is None:
                    return None
                rating = str(cur.get("value_classification") or "")
                prev_val = _safe_float(rows[1].get("value")) if len(rows) > 1 else None
                detail = f"昨日 {int(prev_val)} · 7×24h 风险偏好" if prev_val is not None else "7×24h 全球风险偏好"
                return {
                    "id": "CRYPTO_FNG",
                    "badge": "BTC",
                    "title": "加密市场恐慌与贪婪",
                    "score": round(score, 1),
                    "max_score": 100,
                    "status": _translate_fng_rating(rating),
                    "detail": detail,
                }
            except Exception as exc:
                if self._ops_log is not None:
                    self._ops_log.safe_record_api_error(
                        source="crypto_fng",
                        endpoint=CRYPTO_FNG_URL,
                        method="GET",
                        status_code=getattr(getattr(exc, "response", None), "status_code", None),
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                return None

        try:
            cnn, crypto = await asyncio.gather(_get_cnn(), _get_crypto())
            if cnn:
                gauges.append(cnn)
            if crypto:
                gauges.append(crypto)
        finally:
            if own_client:
                await client.aclose()

        self._sentiment_cache = (time.monotonic(), gauges)
        return gauges

    async def _fetch_live_quotes(self, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._quote_cache and (now - self._quote_cache[0]) < self._quote_ttl:
            return self._quote_cache[1]

        secids = ",".join(a.secid for a in GLOBAL_MARKET_ASSETS)
        params = {
            "fltt": 2,
            "invt": 2,
            "fields": "f12,f13,f14,f2,f3,f4,f15,f16,f17,f18",
            "secids": secids,
        }
        client = self._external_client
        own_client = client is None
        if client is None:
            client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=10.0)
        try:
            resp = await client.get(EASTMONEY_QUOTE_URL, params=params)
            resp.raise_for_status()
            diff = (resp.json().get("data") or {}).get("diff") or []
            by_secid: dict[str, dict[str, Any]] = {}
            for row in diff:
                sid = f"{row.get('f13')}.{row.get('f12')}"
                by_secid[sid] = {
                    "price": _safe_float(row.get("f2")),
                    "change_pct": _safe_float(row.get("f3")),
                    "change": _safe_float(row.get("f4")),
                    "high": _safe_float(row.get("f15")),
                    "low": _safe_float(row.get("f16")),
                    "open": _safe_float(row.get("f17")),
                    "prev_close": _safe_float(row.get("f18")),
                }
            self._quote_cache = (now, by_secid)
            return by_secid
        except Exception as exc:
            if self._ops_log is not None:
                self._ops_log.safe_record_api_error(
                    source="eastmoney",
                    endpoint=EASTMONEY_QUOTE_URL,
                    method="GET",
                    status_code=getattr(getattr(exc, "response", None), "status_code", None),
                    error_type=type(exc).__name__,
                    message=str(exc),
                )
            raise
        finally:
            if own_client:
                await client.aclose()

    async def _fetch_raw_kline(
        self,
        client: httpx.AsyncClient,
        spec: GlobalAssetSpec,
        *,
        klt: int,
        limit: int,
    ) -> list[str]:
        resp = await client.get(
            EASTMONEY_KLINE_URL,
            params={
                "secid": spec.secid,
                "klt": klt,
                "fqt": 1,
                "lmt": limit,
                "end": "20500101",
                "fields1": "f1,f2,f3",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            },
        )
        resp.raise_for_status()
        return list((resp.json().get("data") or {}).get("klines") or [])

    async def _ensure_daily_history(self, force_refresh: bool = False) -> dict[str, list[dict[str, Any]]]:
        now = time.monotonic()
        if not force_refresh and self._daily_cache and (now - self._daily_cache[0]) < self._daily_ttl:
            return self._daily_cache[1]

        async with self._daily_lock:
            now = time.monotonic()
            if not force_refresh and self._daily_cache and (now - self._daily_cache[0]) < self._daily_ttl:
                return self._daily_cache[1]

            client = self._external_client
            own_client = client is None
            if client is None:
                client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=12.0)

            sem = asyncio.Semaphore(8)
            history_map: dict[str, list[dict[str, Any]]] = {}

            async def _fetch_one(spec: GlobalAssetSpec) -> None:
                async with sem:
                    try:
                        raw_rows = await self._fetch_raw_kline(client, spec, klt=101, limit=260)
                        parsed: list[dict[str, Any]] = []
                        prev_c: float | None = None
                        for raw in raw_rows:
                            parts = raw.split(",")
                            if len(parts) < 5:
                                continue
                            date_str = parts[0].strip()[:10]
                            o = _safe_float(parts[1])
                            c = _safe_float(parts[2])
                            h = _safe_float(parts[3])
                            l = _safe_float(parts[4])
                            if c is None:
                                continue
                            chg = (c - prev_c) if prev_c is not None else 0.0
                            chg_pct = ((c - prev_c) / prev_c * 100.0) if (prev_c and prev_c != 0) else 0.0
                            parsed.append(
                                {
                                    "date": date_str,
                                    "open": o if o is not None else c,
                                    "close": c,
                                    "high": h if h is not None else c,
                                    "low": l if l is not None else c,
                                    "prev_close": prev_c,
                                    "change": round(chg, spec.decimals + 1),
                                    "change_pct": round(chg_pct, 2),
                                }
                            )
                            prev_c = c
                        history_map[spec.id] = parsed
                    except Exception:
                        history_map[spec.id] = []

            try:
                await asyncio.gather(*(_fetch_one(a) for a in GLOBAL_MARKET_ASSETS))
            finally:
                if own_client:
                    await client.aclose()

            self._daily_cache = (time.monotonic(), history_map)
            return history_map

    async def get_snapshot(
        self,
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
        market_temperatures: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return grouped global market snapshot (latest live or historical `as_of` date)."""
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None

        if target_date:
            daily_map = await self._ensure_daily_history(force_refresh=force_refresh)
            live_map: dict[str, dict[str, Any]] = {}
            sentiment_gauges: list[dict[str, Any]] = []
        else:
            live_map, daily_map, sentiment_gauges = await asyncio.gather(
                self._fetch_live_quotes(force_refresh=force_refresh),
                self._ensure_daily_history(force_refresh=False),
                self._fetch_sentiment_gauges(force_refresh=force_refresh),
            )

        # Collect sorted timeline dates across all assets (for the interactive history scrubber)
        date_set: set[str] = set()
        for rows in daily_map.values():
            for r in rows:
                date_set.add(r["date"])
        available_dates = sorted(date_set)

        items: list[dict[str, Any]] = []
        for spec in GLOBAL_MARKET_ASSETS:
            hist = daily_map.get(spec.id) or []
            if target_date:
                # Find latest bar <= target_date
                idx = -1
                for i, r in enumerate(hist):
                    if r["date"] <= target_date:
                        idx = i
                    else:
                        break
                if idx >= 0:
                    row = hist[idx]
                    spark_slice = hist[max(0, idx - 29) : idx + 1]
                    items.append(
                        {
                            "id": spec.id,
                            "name": spec.name,
                            "code": spec.code,
                            "group": spec.group,
                            "unit": spec.unit,
                            "decimals": spec.decimals,
                            "research_symbol": spec.research_symbol,
                            "price": row["close"],
                            "change": row["change"],
                            "change_pct": row["change_pct"],
                            "high": row["high"],
                            "low": row["low"],
                            "open": row["open"],
                            "prev_close": row["prev_close"],
                            "actual_date": row["date"],
                            "sparkline": [p["close"] for p in spark_slice],
                        }
                    )
                else:
                    items.append(
                        {
                            "id": spec.id,
                            "name": spec.name,
                            "code": spec.code,
                            "group": spec.group,
                            "unit": spec.unit,
                            "decimals": spec.decimals,
                            "research_symbol": spec.research_symbol,
                            "price": None,
                            "change": None,
                            "change_pct": None,
                            "high": None,
                            "low": None,
                            "open": None,
                            "prev_close": None,
                            "actual_date": None,
                            "sparkline": [],
                        }
                    )
            else:
                q = live_map.get(spec.secid) or {}
                price = q.get("price")
                chg_pct = q.get("change_pct")
                chg = q.get("change")
                last_hist = hist[-1] if hist else None
                if price is None and last_hist is not None:
                    price = last_hist["close"]
                    chg_pct = last_hist["change_pct"]
                    chg = last_hist["change"]
                spark = [p["close"] for p in hist[-30:]]
                if price is not None and (not spark or abs(spark[-1] - price) > 1e-9):
                    spark = (spark + [price])[-30:]
                items.append(
                    {
                        "id": spec.id,
                        "name": spec.name,
                        "code": spec.code,
                        "group": spec.group,
                        "unit": spec.unit,
                        "decimals": spec.decimals,
                        "research_symbol": spec.research_symbol,
                        "price": price,
                        "change": chg,
                        "change_pct": chg_pct,
                        "high": q.get("high") or (last_hist["high"] if last_hist else None),
                        "low": q.get("low") or (last_hist["low"] if last_hist else None),
                        "open": q.get("open") or (last_hist["open"] if last_hist else None),
                        "prev_close": q.get("prev_close") or (last_hist["prev_close"] if last_hist else None),
                        "actual_date": last_hist["date"] if last_hist else None,
                        "sparkline": spark,
                    }
                )

        # Compute derived macro structure ratios (updates seamlessly with timeline `as_of` too!)
        price_by_id = {it["id"]: it["price"] for it in items}
        macro_ratios: list[dict[str, Any]] = []
        xau_p = price_by_id.get("XAU")
        xag_p = price_by_id.get("XAG")
        if xau_p and xag_p and xag_p > 0:
            gsr = round(xau_p / xag_p, 2)
            gsr_status = "白银偏低估/偏避险" if gsr >= 85 else ("白银强势/牛市高潮" if gsr <= 65 else "历史中性区间")
            macro_ratios.append(
                {
                    "id": "GOLD_SILVER_RATIO",
                    "badge": "AU/AG",
                    "title": "金银比 (伦敦金 ÷ 伦敦银)",
                    "value": f"{gsr:.1f}",
                    "status": gsr_status,
                    "detail": f"金 {xau_p:.0f} / 银 {xag_p:.2f} · 历史中枢 65~80",
                }
            )
        us10_p = price_by_id.get("US10Y")
        cn10_p = price_by_id.get("CN10Y")
        if us10_p is not None and cn10_p is not None:
            spread = round(us10_p - cn10_p, 3)
            spread_status = "美债显著高息" if spread >= 2.5 else ("利差收窄利好人民币" if spread <= 1.2 else "中高位利差")
            macro_ratios.append(
                {
                    "id": "US_CN_SPREAD",
                    "badge": "10Y",
                    "title": "中美 10 年期国债利差",
                    "value": f"{spread:+.2f}%",
                    "status": spread_status,
                    "detail": f"美债 {us10_p:.2f}% − 中债 {cn10_p:.2f}%",
                }
            )

        return {
            "as_of": target_date,
            "is_historical": target_date is not None,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "groups": list(GLOBAL_MARKET_GROUPS),
            "items": items,
            "available_dates": available_dates,
            "market_temperatures": market_temperatures or {},
            "sentiment_gauges": sentiment_gauges,
            "macro_ratios": macro_ratios,
        }

    async def get_asset_kline(
        self,
        asset_id: str,
        *,
        period: str = "day",
        as_of: str | None = None,
        intraday_only: bool = False,
        indicators: list[str] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Return OHLCV bars + Python-computed common technical indicators for a global asset."""
        spec = ASSETS_BY_ID.get(asset_id.upper().strip())
        if spec is None:
            raise ValueError(f"未知的全球行情代码: {asset_id}")

        p_key = period.strip().lower()
        if p_key not in KLINE_PERIOD_MAP:
            p_key = "day"
        klt, period_enum, default_limit = KLINE_PERIOD_MAP[p_key]

        cache_key = (spec.id, p_key)
        now = time.monotonic()
        ttl = 25.0 if p_key in ("1m", "5m") else self._kline_ttl
        bars: list[Bar] | None = None
        if not force_refresh and cache_key in self._kline_cache:
            ts, cached_bars = self._kline_cache[cache_key]
            if (now - ts) < ttl:
                bars = cached_bars

        if bars is None:
            client = self._external_client
            own_client = client is None
            if client is None:
                client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=12.0)
            try:
                raw_rows = await self._fetch_raw_kline(client, spec, klt=klt, limit=default_limit)
                bars = _parse_eastmoney_kline_rows(raw_rows, spec, period_enum)
                self._kline_cache[cache_key] = (now, bars)
            finally:
                if own_client:
                    await client.aclose()

        filtered = list(bars)
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None
        if target_date:
            cutoff_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
            filtered = [b for b in filtered if b.timestamp <= cutoff_dt]

        if intraday_only and filtered and p_key in ("1m", "5m"):
            # Slice to the latest trading session day (Beijing date) for clean intraday view
            latest_day = filtered[-1].timestamp.astimezone(SHANGHAI_TZ).date()
            same_day = [b for b in filtered if b.timestamp.astimezone(SHANGHAI_TZ).date() == latest_day]
            if len(same_day) >= 5:
                filtered = same_day

        computed_indicators = (
            compute_common_indicators(filtered, indicators) if indicators and filtered else {}
        )

        return {
            "asset": {
                "id": spec.id,
                "name": spec.name,
                "code": spec.code,
                "group": spec.group,
                "unit": spec.unit,
                "decimals": spec.decimals,
                "research_symbol": spec.research_symbol,
            },
            "period": p_key,
            "timezone": "Asia/Shanghai",
            "as_of": target_date,
            "count": len(filtered),
            "bars": [
                {
                    "time": int(b.timestamp.timestamp()),
                    "timestamp": b.timestamp.isoformat(),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                    "turnover": b.turnover,
                    "session": "intraday",
                }
                for b in filtered
            ],
            "indicators": computed_indicators,
        }
