"""Zero-quota global market snapshot, historical timeline, and multi-period K-line service.

Fetches real-time quotes and daily/hourly/minute K-lines for CN/HK/US/APAC/EU indices,
precious metals & commodities (Gold, Silver, Crude Oil, Copper), FX rates (USD/CNH, DXY,
USD/HKD, USD/JPY, EUR/USD), treasury yields (US10Y, CN10Y), VIX proxy, and Bitcoin ETF
using public zero-auth HTTP market feeds — consuming zero Longbridge monthly quota.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine
from zoneinfo import ZoneInfo

import httpx

from cairn.core.models import Bar, Market, Period, resolve_trading_date
from cairn.data.ops_log import OpsLogDatabase
from cairn.strategy.indicators import compute_common_indicators

EASTMONEY_QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_STOCK_GET_URL = "https://push2.eastmoney.com/api/qt/stock/get"
EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
EASTMONEY_TRENDS_URL = "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
SINA_HQ_URL = "https://hq.sinajs.cn/list="
SINA_FUTURES_DAILY_URL = "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/x=/GlobalFuturesService.getGlobalFuturesDailyKLine"
SINA_FOREX_DAILY_URL = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/x=/NewForexService.getDayKLine"
SINA_FOREX_MIN_URL = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/x=/NewForexService.getMinKline"
SINA_US_MIN_URL = "https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/x=/US_MinKService.getMinK"
SINA_CN_MIN_URL = "https://quotes.sina.cn/cn/api/jsonp_v2.php/x=/CN_MarketDataService.getKLineData"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TENCENT_US_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get"
SINA_HEADERS = {
    "Referer": "https://finance.sina.com.cn/",
}
CNN_FNG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CRYPTO_FNG_URL = "https://api.alternative.me/fng/?limit=1095"
EASTMONEY_US_MACRO_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
US_CPI_INDICATOR_ID = "EMG00000733"
US_CORE_CPI_INDICATOR_ID = "EMG00000746"
US_CORE_PPI_YOY_ID = "EMG00177799"
US_PPI_MOM_ID = "EMG00177897"
US_FED_UPPER_ID = "EMG00342250"
US_FED_LOWER_ID = "EMG00358536"
US_ISM_MFG_PMI_ID = "EMG00002790"
US_ISM_SVC_PMI_ID = "EMG00002791"
DEFAULT_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
NEW_YORK_TZ = ZoneInfo("America/New_York")
TOKYO_TZ = ZoneInfo("Asia/Tokyo")
SEOUL_TZ = ZoneInfo("Asia/Seoul")
BERLIN_TZ = ZoneInfo("Europe/Berlin")
LONDON_TZ = ZoneInfo("Europe/London")


def _asset_exchange_tz(spec: GlobalAssetSpec) -> ZoneInfo:
    """Return the native exchange timezone used by Eastmoney/Sina intraday feeds for this asset."""
    if spec.group == "us" or spec.id in ("VXX", "IBIT"):
        return NEW_YORK_TZ
    if spec.id == "N225":
        return TOKYO_TZ
    if spec.id == "KOSPI":
        return SEOUL_TZ
    if spec.id == "GDAXI":
        return BERLIN_TZ
    if spec.id == "FTSE":
        return LONDON_TZ
    return SHANGHAI_TZ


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
    yahoo_symbol: str | None = None
    tencent_symbol: str | None = None
    sina_quote: str | None = None
    sina_kline: str | None = None  # Prefix: fut:<sym> | fx:<sym> | us:<sym> | cn:<sym>
    jin10_code: str | None = None  # Optional Jin10 MCP quote code for cross-provider fallback


GLOBAL_ASSET_JIN10_MAP: dict[str, str] = {
    "SZZS": "000001",
    "SZCZ": "399001",
    "CYBZ": "399006",
    "HS300": "000300",
    "HSI": "HSI",
    "SPX": "SPX",
    "DJI": "DJI",
    "N225": "N225",
    "KOSPI": "KS11",
    "GDAXI": "GDAXI",
    "FTSE": "FTSE",
    "XAU": "XAUUSD",
    "XAG": "XAGUSD",
    "CL": "USOIL",
    "BRENT": "UKOIL",
    "USDCNH": "USDCNH",
    "USDHKD": "USDHKD",
    "USDJPY": "USDJPY",
    "EURUSD": "EURUSD",
}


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
    GlobalAssetSpec("SZZS", "1.000001", "上证指数", "000001.SH", "cn", "", 2, "000001.SH", Market.CN, "000001.SS", "sh000001", "s_sh000001", "cn:sh000001"),
    GlobalAssetSpec("SZCZ", "0.399001", "深证成指", "399001.SZ", "cn", "", 2, "399001.SZ", Market.CN, "399001.SZ", "sz399001", "s_sz399001", "cn:sz399001"),
    GlobalAssetSpec("CYBZ", "0.399006", "创业板指", "399006.SZ", "cn", "", 2, "399006.SZ", Market.CN, "399006.SZ", "sz399006", "s_sz399006", "cn:sz399006"),
    GlobalAssetSpec("HS300", "1.000300", "沪深300", "000300.SH", "cn", "", 2, "000300.SH", Market.CN, "000300.SS", "sh000300", "s_sh000300", "cn:sh000300"),
    GlobalAssetSpec("KC50", "1.000688", "科创50", "000688.SH", "cn", "", 2, "000688.SH", Market.CN, "000688.SS", "sh000688", "s_sh000688", "cn:sh000688"),
    GlobalAssetSpec("ZZ500", "1.000905", "中证500", "000905.SH", "cn", "", 2, "000905.SH", Market.CN, "000905.SS", "sh000905", "s_sh000905", "cn:sh000905"),
    # HK
    GlobalAssetSpec("HSI", "100.HSI", "恒生指数", "HSI.HK", "hk", "", 2, "HSI.HK", Market.HK, "^HSI", "hkHSI", "rt_hkHSI"),
    GlobalAssetSpec("HSTECH", "124.HSTECH", "恒生科技", "HSTECH.HK", "hk", "", 2, "HSTECH.HK", Market.HK, None, "hkHSTECH", "rt_hkHSTECH"),
    GlobalAssetSpec("HSCEI", "100.HSCEI", "恒生国企", "HSCEI.HK", "hk", "", 2, "HSCEI.HK", Market.HK, "^HSCE", "hkHSCEI", "rt_hkHSCEI"),
    # US
    GlobalAssetSpec("SPX", "100.SPX", "标普500", ".SPX.US", "us", "", 2, ".SPX.US", Market.US, "^GSPC", "us.INX", "gb_$inx", "us:.INX"),
    GlobalAssetSpec("IXIC", "100.NDX", "纳斯达克综合", ".IXIC.US", "us", "", 2, ".IXIC.US", Market.US, "^IXIC", "us.IXIC", "gb_ixic", "us:.IXIC"),
    GlobalAssetSpec("NDX100", "100.NDX100", "纳指100", ".NDX.US", "us", "", 2, ".NDX.US", Market.US, "^NDX", "us.NDX", "gb_ndx", "us:.NDX"),
    GlobalAssetSpec("DJI", "100.DJIA", "道琼斯指数", ".DJI.US", "us", "", 2, ".DJI.US", Market.US, "^DJI", "us.DJI", "gb_dji", "us:.DJI"),
    GlobalAssetSpec("IWM", "107.IWM", "罗素2000 ETF", "IWM.US", "us", "USD", 2, "IWM.US", Market.US, "IWM", "usIWM.N", "gb_iwm", "us:IWM"),
    # APAC & Europe
    GlobalAssetSpec("N225", "100.N225", "日经225", "N225", "apac_eu", "", 2, "EWJ.US", Market.US, "^N225", None, "b_NKY"),
    GlobalAssetSpec("KOSPI", "100.KS11", "韩国KOSPI", "KOSPI", "apac_eu", "", 2, "EWY.US", Market.US, "^KS11", None, "b_KOSPI"),
    GlobalAssetSpec("TWII", "100.TWII", "台湾加权", "TWII", "apac_eu", "", 2, None, Market.US, "^TWII", None, "b_TWSE"),
    GlobalAssetSpec("GDAXI", "100.GDAXI", "德国DAX30", "GDAXI", "apac_eu", "", 2, "EWG.US", Market.US, "^GDAXI", None, "b_DAX"),
    GlobalAssetSpec("FTSE", "100.FTSE", "英国富时100", "FTSE", "apac_eu", "", 2, "EWU.US", Market.US, "^FTSE", None, "b_UKX"),
    # Commodities
    GlobalAssetSpec("XAU", "122.XAU", "伦敦金 (现货黄金)", "XAU/USD", "commodities", "USD/oz", 2, "GLD.US", Market.US, "GC=F", None, "hf_XAU", "fut:XAU"),
    GlobalAssetSpec("GC", "101.GC00Y", "COMEX黄金主力", "GC00Y", "commodities", "USD/oz", 2, "518880.SH", Market.CN, "GC=F", None, "hf_GC", "fut:GC"),
    GlobalAssetSpec("XAG", "122.XAG", "伦敦银 (现货白银)", "XAG/USD", "commodities", "USD/oz", 3, "SLV.US", Market.US, "SI=F", None, "hf_XAG", "fut:XAG"),
    GlobalAssetSpec("CL", "102.CL00Y", "WTI原油", "CL00Y", "commodities", "USD/bbl", 2, "USO.US", Market.US, "CL=F", None, "hf_CL", "fut:CL"),
    GlobalAssetSpec("BRENT", "112.B00Y", "布伦特原油", "B00Y", "commodities", "USD/bbl", 2, "USO.US", Market.US, "BZ=F", None, "hf_OIL", "fut:OIL"),
    GlobalAssetSpec("HG", "101.HG00Y", "COMEX铜 (铜博士)", "HG00Y", "commodities", "USD/lb", 3, None, Market.US, "HG=F", None, "hf_HG", "fut:HG"),
    # FX & Macro Anchors
    GlobalAssetSpec("USDCNH", "133.USDCNH", "离岸人民币", "USD/CNH", "fx_macro", "", 4, None, Market.CN, "CNY=X", None, "fx_susdcnh", "fx:fx_susdcnh"),
    GlobalAssetSpec("DXY", "100.UDI", "美元指数", "DXY", "fx_macro", "", 2, "UUP.US", Market.US, "DX-Y.NYB", None, "DINIW", "fx:DINIW"),
    GlobalAssetSpec("USDHKD", "119.USDHKD", "美元兑港币", "USD/HKD", "fx_macro", "", 4, None, Market.HK, "HKD=X", None, "fx_susdhkd", "fx:fx_susdhkd"),
    GlobalAssetSpec("USDJPY", "119.USDJPY", "美元兑日元", "USD/JPY", "fx_macro", "", 3, None, Market.US, "JPY=X", None, "fx_susdjpy", "fx:fx_susdjpy"),
    GlobalAssetSpec("EURUSD", "119.EURUSD", "欧元兑美元", "EUR/USD", "fx_macro", "", 4, None, Market.US, "EURUSD=X", None, "fx_seurusd", "fx:fx_seurusd"),
    GlobalAssetSpec("US10Y", "171.US10Y", "10年期美债收益率", "US10Y", "fx_macro", "%", 3, "TLT.US", Market.US, "^TNX"),
    GlobalAssetSpec("CN10Y", "171.CN10Y", "10年期中债收益率", "CN10Y", "fx_macro", "%", 3, None, Market.CN, None),
    GlobalAssetSpec("VXX", "107.VXX", "恐慌波动率 (VXX)", "VXX", "fx_macro", "", 2, ".VIX.US", Market.US, "VXX", "usVXX.N", "gb_vxx", "us:VXX"),
    GlobalAssetSpec("IBIT", "105.IBIT", "比特币 ETF (IBIT)", "IBIT.US", "fx_macro", "USD", 2, "IBIT.US", Market.US, "IBIT", "usIBIT.OQ", "gb_ibit", "us:IBIT"),
)

ASSETS_BY_ID: dict[str, GlobalAssetSpec] = {a.id: a for a in GLOBAL_MARKET_ASSETS}

KLINE_PERIOD_MAP: dict[str, tuple[int, Period, int]] = {
    # period_key -> (eastmoney klt, cairn Period, default bar limit)
    "day": (101, Period("day"), 800),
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
    intraday_tz = _asset_exchange_tz(spec)
    for raw in rows:
        parts = raw.split(",")
        if len(parts) < 5:
            continue
        ts_str = parts[0].strip()
        try:
            if len(ts_str) == 10:
                dt_local = datetime.strptime(ts_str, "%Y-%m-%d").replace(hour=15, minute=0, tzinfo=SHANGHAI_TZ)
            else:
                dt_local = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=intraday_tz)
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


def _is_eastmoney_block_error(exc: Exception) -> bool:
    """Return True when Eastmoney disconnects, times out, or returns a WAF/upstream block status."""
    if isinstance(
        exc,
        (
            httpx.RemoteProtocolError,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.TimeoutException,
        ),
    ):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (403, 429, 502, 503, 504)
    return False


def _bars_to_daily_rows(bars: list[Bar], spec: GlobalAssetSpec) -> list[dict[str, Any]]:
    """Convert ascending daily `Bar` list to snapshot timeline history rows."""
    parsed: list[dict[str, Any]] = []
    prev_c: float | None = None
    for b in bars:
        date_str = b.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
        c = b.close
        chg = (c - prev_c) if prev_c is not None else 0.0
        chg_pct = ((c - prev_c) / prev_c * 100.0) if (prev_c and prev_c != 0) else 0.0
        parsed.append(
            {
                "date": date_str,
                "open": b.open,
                "close": c,
                "high": b.high,
                "low": b.low,
                "prev_close": prev_c,
                "change": round(chg, spec.decimals + 1),
                "change_pct": round(chg_pct, 2),
            }
        )
        prev_c = c
    return parsed


def _parse_yahoo_chart_bars(
    payload: dict[str, Any],
    spec: GlobalAssetSpec,
    period_enum: Period,
) -> list[Bar]:
    """Parse Yahoo Finance `/v8/finance/chart` response into `Bar` objects."""
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        return []
    res0 = results[0] or {}
    meta = res0.get("meta") or {}
    timestamps = res0.get("timestamp") or []
    quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    volumes = quotes.get("volume") or []

    gmtoffset = int(meta.get("gmtoffset") or 0)
    exch_tz = timezone(timedelta(seconds=gmtoffset))

    if period_enum == Period.DAY:
        by_date: dict[str, Bar] = {}
        for i, ts in enumerate(timestamps):
            ts_val = _safe_float(ts)
            c = _safe_float(closes[i]) if i < len(closes) else None
            if ts_val is None or c is None:
                continue
            o = _safe_float(opens[i]) if i < len(opens) else None
            h = _safe_float(highs[i]) if i < len(highs) else None
            l = _safe_float(lows[i]) if i < len(lows) else None
            v = int(_safe_float(volumes[i]) or 0) if i < len(volumes) else 0
            d_str = datetime.fromtimestamp(ts_val, tz=exch_tz).strftime("%Y-%m-%d")
            dt_utc = datetime.strptime(d_str, "%Y-%m-%d").replace(
                hour=15, minute=0, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
            by_date[d_str] = Bar(
                symbol=spec.code,
                market=spec.market,
                period=period_enum,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else max(o or c, c),
                low=l if l is not None else min(o or c, c),
                close=c,
                volume=max(0, v),
                raw_volume=max(0, v),
                turnover=0.0,
            )
        return [by_date[k] for k in sorted(by_date.keys())]

    bars: list[Bar] = []
    for i, ts in enumerate(timestamps):
        ts_val = _safe_float(ts)
        c = _safe_float(closes[i]) if i < len(closes) else None
        if ts_val is None or c is None:
            continue
        o = _safe_float(opens[i]) if i < len(opens) else None
        h = _safe_float(highs[i]) if i < len(highs) else None
        l = _safe_float(lows[i]) if i < len(lows) else None
        v = int(_safe_float(volumes[i]) or 0) if i < len(volumes) else 0
        dt_utc = datetime.fromtimestamp(ts_val, tz=timezone.utc)
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=period_enum,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else max(o or c, c),
                low=l if l is not None else min(o or c, c),
                close=c,
                volume=max(0, v),
                raw_volume=max(0, v),
                turnover=0.0,
            )
        )
    return bars


def _parse_tencent_kline_bars(
    payload: dict[str, Any],
    tencent_symbol: str,
    spec: GlobalAssetSpec,
    period_enum: Period,
) -> list[Bar]:
    """Parse Tencent `fqkline/get` daily rows `[date, open, close, high, low, volume]`."""
    node = (payload.get("data") or {}).get(tencent_symbol) or {}
    rows = node.get("qfqday") or node.get("day") or []
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        d_str = str(row[0]).strip()[:10]
        try:
            dt_utc = datetime.strptime(d_str, "%Y-%m-%d").replace(
                hour=15, minute=0, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
        except ValueError:
            continue
        o = _safe_float(row[1])
        c = _safe_float(row[2])
        h = _safe_float(row[3])
        l = _safe_float(row[4])
        if c is None:
            continue
        vol = int(_safe_float(row[5]) or 0) if len(row) > 5 else 0
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=period_enum,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=l if l is not None else c,
                close=c,
                volume=max(0, vol),
                raw_volume=max(0, vol),
                turnover=0.0,
            )
        )
    return bars


def _extract_jsonp_payload(text: str) -> Any:
    """Extract JSON payload from Sina JSONP response like `/*...*/x=([...]);` or `x=("...");`."""
    m = re.search(r"=\s*\((.*)\)\s*;?\s*$", text.strip(), re.S)
    raw = m.group(1).strip() if m else text.strip()
    return json.loads(raw)


def _normalize_hg_price(val: float | None, spec: GlobalAssetSpec) -> float | None:
    """Sina reports COMEX copper (`HG`) in US cents/lb (~560); normalize to USD/lb (~5.60)."""
    if val is None:
        return None
    if spec.id == "HG" and val > 50.0:
        return round(val / 100.0, 4)
    return val


def _parse_sina_batch_quotes(text: str) -> dict[str, dict[str, Any]]:
    """Parse single-request `hq.sinajs.cn/list=...` response into `secid -> quote dict`."""
    spec_by_sina = {a.sina_quote: a for a in GLOBAL_MARKET_ASSETS if a.sina_quote}
    by_secid: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("var hq_str_") or '="' not in line:
            continue
        key = line.split("=", 1)[0].removeprefix("var hq_str_").strip()
        spec = spec_by_sina.get(key)
        if spec is None:
            continue
        raw_val = line.split('="', 1)[1].rsplit('"', 1)[0]
        if not raw_val:
            continue
        parts = raw_val.split(",")

        price: float | None = None
        chg: float | None = None
        chg_pct: float | None = None
        high: float | None = None
        low: float | None = None
        open_p: float | None = None
        prev_close: float | None = None

        if key.startswith("s_") and len(parts) >= 4:
            price = _safe_float(parts[1])
            chg = _safe_float(parts[2])
            chg_pct = _safe_float(parts[3])
            if price is not None and chg is not None:
                prev_close = round(price - chg, spec.decimals + 2)
        elif key.startswith("rt_hk") and len(parts) >= 9:
            open_p = _safe_float(parts[2])
            prev_close = _safe_float(parts[3])
            high = _safe_float(parts[4])
            low = _safe_float(parts[5])
            price = _safe_float(parts[6])
            chg = _safe_float(parts[7])
            chg_pct = _safe_float(parts[8])
        elif key.startswith("gb_") and len(parts) >= 8:
            price = _safe_float(parts[1])
            chg_pct = _safe_float(parts[2])
            chg = _safe_float(parts[4])
            open_p = _safe_float(parts[5])
            high = _safe_float(parts[6])
            low = _safe_float(parts[7])
            prev_close = _safe_float(parts[26]) if len(parts) > 26 else None
            if prev_close is None and price is not None and chg is not None:
                prev_close = round(price - chg, spec.decimals + 2)
        elif key.startswith("b_") and len(parts) >= 4:
            price = _safe_float(parts[1])
            chg = _safe_float(parts[2])
            chg_pct = _safe_float(parts[3])
            if len(parts) >= 12:
                open_p = _safe_float(parts[8])
                prev_close = _safe_float(parts[9])
                high = _safe_float(parts[10])
                low = _safe_float(parts[11])
            elif price is not None and chg is not None:
                prev_close = round(price - chg, spec.decimals + 2)
        elif key.startswith("hf_") and len(parts) >= 9:
            price = _normalize_hg_price(_safe_float(parts[0]), spec)
            high = _normalize_hg_price(_safe_float(parts[4]), spec)
            low = _normalize_hg_price(_safe_float(parts[5]), spec)
            prev_close = _normalize_hg_price(_safe_float(parts[7]), spec)
            open_p = _normalize_hg_price(_safe_float(parts[8]), spec)
            if price is not None and prev_close is not None and prev_close != 0:
                chg = round(price - prev_close, spec.decimals + 2)
                chg_pct = round(chg / prev_close * 100.0, 2)
        elif (key.startswith("fx_") or key == "DINIW") and len(parts) >= 9:
            price = _safe_float(parts[8]) or _safe_float(parts[1])
            prev_close = _safe_float(parts[3])
            open_p = _safe_float(parts[5])
            high = _safe_float(parts[6])
            low = _safe_float(parts[7])
            if price is not None and prev_close is not None and prev_close != 0:
                chg = round(price - prev_close, spec.decimals + 2)
                chg_pct = round(chg / prev_close * 100.0, 2)

        if price is None:
            continue
        by_secid[spec.secid] = {
            "price": price,
            "change": chg,
            "change_pct": chg_pct,
            "high": high,
            "low": low,
            "open": open_p,
            "prev_close": prev_close,
        }
    return by_secid


def _parse_sina_futures_daily_bars(text: str, spec: GlobalAssetSpec) -> list[Bar]:
    """Parse Sina `GlobalFuturesService.getGlobalFuturesDailyKLine` JSONP array."""
    rows = _extract_jsonp_payload(text)
    if not isinstance(rows, list):
        return []
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        d_str = str(row.get("date") or "").strip()[:10]
        if len(d_str) != 10:
            continue
        try:
            dt_utc = datetime.strptime(d_str, "%Y-%m-%d").replace(
                hour=15, minute=0, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
        except ValueError:
            continue
        c = _normalize_hg_price(_safe_float(row.get("close")), spec)
        if c is None:
            continue
        o = _normalize_hg_price(_safe_float(row.get("open")), spec)
        h = _normalize_hg_price(_safe_float(row.get("high")), spec)
        l = _normalize_hg_price(_safe_float(row.get("low")), spec)
        vol = int(_safe_float(row.get("volume")) or 0)
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=Period.DAY,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=l if l is not None else c,
                close=c,
                volume=max(0, vol),
                raw_volume=max(0, vol),
                turnover=0.0,
            )
        )
    return bars


def _parse_sina_forex_daily_bars(text: str, spec: GlobalAssetSpec) -> list[Bar]:
    """Parse Sina `NewForexService.getDayKLine` pipe-delimited string `date,open,low,high,close,|...`."""
    raw = _extract_jsonp_payload(text)
    if not isinstance(raw, str):
        return []
    bars: list[Bar] = []
    for chunk in raw.split("|"):
        parts = [p.strip() for p in chunk.split(",")]
        if len(parts) < 5:
            continue
        d_str = parts[0][:10]
        if len(d_str) != 10:
            continue
        try:
            dt_utc = datetime.strptime(d_str, "%Y-%m-%d").replace(
                hour=15, minute=0, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
        except ValueError:
            continue
        o = _safe_float(parts[1])
        l = _safe_float(parts[2])
        h = _safe_float(parts[3])
        c = _safe_float(parts[4])
        if c is None:
            continue
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=Period.DAY,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=l if l is not None else c,
                close=c,
                volume=0,
                raw_volume=0,
                turnover=0.0,
            )
        )
    return bars


def _parse_sina_intraday_bars(
    text: str,
    spec: GlobalAssetSpec,
    period_enum: Period,
    *,
    source_tz: ZoneInfo = SHANGHAI_TZ,
) -> list[Bar]:
    """Parse Sina intraday JSONP array (`{d/day, o/open, h/high, l/low, c/close, v/volume}`)."""
    rows = _extract_jsonp_payload(text)
    if not isinstance(rows, list):
        return []
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts_str = str(row.get("d") or row.get("day") or "").strip()
        if len(ts_str) < 16:
            continue
        try:
            dt_utc = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=source_tz).astimezone(timezone.utc)
        except ValueError:
            continue
        c = _safe_float(row.get("c") if "c" in row else row.get("close"))
        if c is None:
            continue
        o = _safe_float(row.get("o") if "o" in row else row.get("open"))
        h = _safe_float(row.get("h") if "h" in row else row.get("high"))
        l = _safe_float(row.get("l") if "l" in row else row.get("low"))
        vol = int(_safe_float(row.get("v") if "v" in row else row.get("volume")) or 0)
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=period_enum,
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=l if l is not None else c,
                close=c,
                volume=max(0, vol),
                raw_volume=max(0, vol),
                turnover=0.0,
            )
        )
    return bars


def _parse_eastmoney_trends_bars(payload: dict[str, Any], spec: GlobalAssetSpec) -> list[Bar]:
    """Parse Eastmoney `trends2/get` intraday minute points as fallback 1m bars."""
    rows = ((payload.get("data") or {}).get("trends")) or []
    intraday_tz = _asset_exchange_tz(spec)
    bars: list[Bar] = []
    for raw in rows:
        parts = str(raw).split(",")
        if len(parts) < 2:
            continue
        ts_str = parts[0].strip()
        try:
            dt_utc = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=intraday_tz).astimezone(timezone.utc)
        except ValueError:
            continue
        if len(parts) >= 5:
            o = _safe_float(parts[1])
            c = _safe_float(parts[2])
            h = _safe_float(parts[3])
            l = _safe_float(parts[4])
            vol = int(_safe_float(parts[5]) or 0) if len(parts) > 5 else 0
            turnover = float(_safe_float(parts[6]) or 0.0) if len(parts) > 6 else 0.0
        else:
            c = _safe_float(parts[1])
            o = h = l = c
            vol = 0
            turnover = 0.0
        if c is None:
            continue
        bars.append(
            Bar(
                symbol=spec.code,
                market=spec.market,
                period=Period("1m"),
                timestamp=dt_utc,
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=l if l is not None else c,
                close=c,
                volume=max(0, vol),
                raw_volume=max(0, vol),
                turnover=max(0.0, turnover),
            )
        )
    return bars


class GlobalMarketService:
    """Fetches & caches global market quotes, 3-year daily timeline history, macro bundles, and multi-period K-lines.

    Supports layered disk persistence (atomic JSON snapshot), shared httpx connection pooling,
    stale-while-revalidate (SWR) background refreshes, and split quote/timeline/macro endpoints.
    """

    _DISK_CACHE_VERSION = 1
    _DISK_MAX_AGE_SECONDS = 7 * 86400.0

    def __init__(
        self,
        *,
        quote_ttl_seconds: float = 20.0,
        daily_history_ttl_seconds: float = 7200.0,
        sentiment_ttl_seconds: float = 1800.0,
        macro_econ_ttl_seconds: float = 21600.0,
        kline_ttl_seconds: float = 60.0,
        eastmoney_cooldown_seconds: float = 300.0,
        macro_max_concurrency: int = 4,
        macro_retry_attempts: int = 2,
        macro_retry_backoff_seconds: float = 0.35,
        cache_path: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        ops_log: OpsLogDatabase | None = None,
        jin10_service: Any | None = None,
    ) -> None:
        self._quote_ttl = quote_ttl_seconds
        self._daily_ttl = daily_history_ttl_seconds
        self._sentiment_ttl = sentiment_ttl_seconds
        self._macro_econ_ttl = macro_econ_ttl_seconds
        self._kline_ttl = kline_ttl_seconds
        self._cooldown_seconds = eastmoney_cooldown_seconds
        self._macro_max_concurrency = max(1, macro_max_concurrency)
        self._macro_retry_attempts = max(0, macro_retry_attempts)
        self._macro_retry_backoff = max(0.0, macro_retry_backoff_seconds)
        self._cache_path = cache_path
        self._external_client = http_client
        self._shared_client: httpx.AsyncClient | None = None
        self._ops_log = ops_log
        self._jin10_service = jin10_service

        self._quote_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._quote_lock = asyncio.Lock()
        self._daily_cache: tuple[float, dict[str, list[dict[str, Any]]]] | None = None
        self._daily_lock = asyncio.Lock()
        self._sentiment_cache: tuple[float, list[dict[str, Any]], dict[str, list[dict[str, Any]]]] | None = None
        self._sentiment_lock = asyncio.Lock()
        self._macro_econ_cache: tuple[float, float, dict[str, list[dict[str, Any]]]] | None = None
        self._macro_econ_lock = asyncio.Lock()
        self._kline_cache: dict[tuple[str, str], tuple[float, list[Bar]]] = {}
        self._eastmoney_ulist_blocked_until: float = 0.0
        self._eastmoney_kline_blocked_until: float = 0.0
        self._last_quote_source: str = "eastmoney"

        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}
        self._persist_lock = asyncio.Lock()
        self._persist_task: asyncio.Task[Any] | None = None
        self._persist_dirty: bool = False

        if self._cache_path is not None:
            self._load_disk_cache()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._shared_client is None or self._shared_client.is_closed:
            self._shared_client = httpx.AsyncClient(
                headers={"User-Agent": DEFAULT_UA},
                timeout=12.0,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return self._shared_client

    async def aclose(self) -> None:
        """Cancel in-flight SWR/persist tasks and close the shared HTTP connection pool."""
        tasks = list(self._bg_tasks.values())
        self._bg_tasks.clear()
        if self._persist_task is not None and not self._persist_task.done():
            tasks.append(self._persist_task)
        self._persist_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._shared_client is not None and not self._shared_client.is_closed:
            await self._shared_client.aclose()
        self._shared_client = None

    def _load_disk_cache(self) -> None:
        path = self._cache_path
        if path is None or not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict) or raw.get("version") != self._DISK_CACHE_VERSION:
            return

        now_wall = time.time()
        now_mono = time.monotonic()

        def _restore_mono(entry: Any) -> float | None:
            if not isinstance(entry, dict):
                return None
            saved_at = _safe_float(entry.get("saved_at"))
            if saved_at is None:
                return None
            age = max(0.0, now_wall - saved_at)
            if age > self._DISK_MAX_AGE_SECONDS:
                return None
            return now_mono - age

        q_entry = raw.get("quotes")
        q_ts = _restore_mono(q_entry)
        if q_ts is not None and isinstance(q_entry.get("data"), dict) and q_entry["data"]:
            self._quote_cache = (q_ts, q_entry["data"])
            src = q_entry.get("source")
            if isinstance(src, str) and src.strip():
                self._last_quote_source = src.strip()

        d_entry = raw.get("daily")
        d_ts = _restore_mono(d_entry)
        if d_ts is not None and isinstance(d_entry.get("data"), dict) and any(
            bool(v) for v in d_entry["data"].values() if isinstance(v, list)
        ):
            self._daily_cache = (d_ts, d_entry["data"])

        s_entry = raw.get("sentiment")
        s_ts = _restore_mono(s_entry)
        if s_ts is not None and isinstance(s_entry.get("gauges"), list) and isinstance(s_entry.get("history"), dict):
            if s_entry["gauges"] or s_entry["history"]:
                self._sentiment_cache = (s_ts, s_entry["gauges"], s_entry["history"])

        m_entry = raw.get("macro_econ")
        m_ts = _restore_mono(m_entry)
        if m_ts is not None and isinstance(m_entry.get("data"), dict) and any(
            bool(v) for v in m_entry["data"].values() if isinstance(v, list)
        ):
            ttl = _safe_float(m_entry.get("ttl")) or self._macro_econ_ttl
            self._macro_econ_cache = (m_ts, ttl, m_entry["data"])

    def _build_disk_cache_payload(self) -> dict[str, Any]:
        now_wall = time.time()
        now_mono = time.monotonic()

        def _wall_ts(mono_ts: float) -> float:
            return now_wall - max(0.0, now_mono - mono_ts)

        payload: dict[str, Any] = {"version": self._DISK_CACHE_VERSION}
        if self._quote_cache and self._quote_cache[1]:
            payload["quotes"] = {
                "saved_at": _wall_ts(self._quote_cache[0]),
                "source": self._last_quote_source,
                "data": self._quote_cache[1],
            }
        if self._daily_cache and any(bool(v) for v in self._daily_cache[1].values()):
            payload["daily"] = {
                "saved_at": _wall_ts(self._daily_cache[0]),
                "data": self._daily_cache[1],
            }
        if self._sentiment_cache and (self._sentiment_cache[1] or self._sentiment_cache[2]):
            payload["sentiment"] = {
                "saved_at": _wall_ts(self._sentiment_cache[0]),
                "gauges": self._sentiment_cache[1],
                "history": self._sentiment_cache[2],
            }
        if self._macro_econ_cache and any(bool(v) for v in self._macro_econ_cache[2].values()):
            payload["macro_econ"] = {
                "saved_at": _wall_ts(self._macro_econ_cache[0]),
                "ttl": self._macro_econ_cache[1],
                "data": self._macro_econ_cache[2],
            }
        return payload

    @staticmethod
    def _write_disk_cache_sync(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _schedule_persist_disk_cache(self) -> None:
        if self._cache_path is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._persist_dirty = True
        if self._persist_task is not None and not self._persist_task.done():
            return
        path = self._cache_path

        async def _persist() -> None:
            try:
                async with self._persist_lock:
                    while self._persist_dirty:
                        self._persist_dirty = False
                        payload = self._build_disk_cache_payload()
                        await asyncio.to_thread(self._write_disk_cache_sync, path, payload)
            except Exception:
                pass
            finally:
                self._persist_task = None
                if self._persist_dirty:
                    self._schedule_persist_disk_cache()

        self._persist_task = loop.create_task(_persist())

    def _schedule_bg_refresh(
        self,
        key: str,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
    ) -> None:
        existing = self._bg_tasks.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            try:
                await coro_factory()
            except Exception:
                pass
            finally:
                if self._bg_tasks.get(key) is task:
                    self._bg_tasks.pop(key, None)

        task = loop.create_task(_runner())
        self._bg_tasks[key] = task

    async def warm_cache(self) -> None:
        """Best-effort startup cache warmup (skips fresh disk-hydrated buckets)."""
        await asyncio.gather(
            self._fetch_live_quotes(force_refresh=False, allow_stale=False),
            self._ensure_daily_history(force_refresh=False, allow_stale=False),
            self._fetch_sentiment_bundle(force_refresh=False, allow_stale=False),
            self._fetch_macro_economy_bundle(force_refresh=False, allow_stale=False),
            return_exceptions=True,
        )

    def _is_macro_econ_cache_complete(self) -> bool:
        if not self._macro_econ_cache:
            return False
        cached_at, ttl, bundle = self._macro_econ_cache
        return (time.monotonic() - cached_at) < ttl and bool(bundle) and all(
            bool(rows) for rows in bundle.values()
        )

    async def _fetch_macro_economy_bundle(
        self,
        force_refresh: bool = False,
        *,
        allow_stale: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch 3+ years of 8 core CN & US macro economy monthly series (6-hour TTL, zero LB quota)."""
        now = time.monotonic()
        if not force_refresh and self._macro_econ_cache:
            cached_at, ttl, bundle = self._macro_econ_cache
            if (now - cached_at) < ttl:
                return bundle
            if allow_stale and any(bool(rows) for rows in bundle.values()):
                self._schedule_bg_refresh(
                    "macro_econ",
                    lambda: self._fetch_macro_economy_bundle(force_refresh=True, allow_stale=False),
                )
                return bundle

        async with self._macro_econ_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._macro_econ_cache
                and (now - self._macro_econ_cache[0]) < self._macro_econ_cache[1]
            ):
                return self._macro_econ_cache[2]

            client = self._get_http_client()
            sem = asyncio.Semaphore(self._macro_max_concurrency)

            async def _request_macro_rows(params: dict[str, Any], label: str) -> list[dict[str, Any]]:
                for attempt in range(self._macro_retry_attempts + 1):
                    try:
                        async with sem:
                            resp = await client.get(EASTMONEY_US_MACRO_URL, params=params, timeout=15.0)
                        resp.raise_for_status()
                        return ((resp.json() or {}).get("result") or {}).get("data") or []
                    except Exception as exc:
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        retryable = isinstance(
                            exc, (httpx.TimeoutException, httpx.TransportError)
                        ) or (status_code in (429, 500, 502, 503, 504))
                        if retryable and attempt < self._macro_retry_attempts:
                            delay = self._macro_retry_backoff * (2**attempt)
                            if delay > 0:
                                await asyncio.sleep(delay)
                            continue
                        if self._ops_log is not None:
                            self._ops_log.safe_record_api_error(
                                source="eastmoney_macro",
                                endpoint=EASTMONEY_US_MACRO_URL,
                                method="GET",
                                status_code=status_code,
                                error_type=type(exc).__name__,
                                message=f"{label}: {exc}",
                            )
                        return []
                return []

            async def _fetch_us_series(indicator_id: str) -> dict[str, float]:
                rows = await _request_macro_rows(
                    {
                        "reportName": "RPT_ECONOMICVALUE_USA",
                        "columns": "REPORT_DATE,INDICATOR_ID,VALUE",
                        "filter": f'(INDICATOR_ID="{indicator_id}")',
                        "pageNumber": 1,
                        "pageSize": 48,
                        "sortColumns": "REPORT_DATE",
                        "sortTypes": -1,
                    },
                    label=indicator_id,
                )
                out: dict[str, float] = {}
                for row in rows:
                    val = _safe_float(row.get("VALUE"))
                    d = str(row.get("REPORT_DATE") or "").strip()[:10]
                    if val is not None and len(d) == 10:
                        out[d] = round(val, 2)
                return out

            async def _fetch_cn_table(report_name: str, columns: str) -> list[dict[str, Any]]:
                return await _request_macro_rows(
                    {
                        "reportName": report_name,
                        "columns": columns,
                        "pageNumber": 1,
                        "pageSize": 48,
                        "sortColumns": "REPORT_DATE",
                        "sortTypes": -1,
                    },
                    label=report_name,
                )

            (
                us_cpi_map,
                us_core_cpi_map,
                us_core_ppi_map,
                us_ppi_mom_map,
                us_fed_upper_map,
                us_fed_lower_map,
                us_ism_mfg_map,
                us_ism_svc_map,
                cn_cpi_rows,
                cn_ppi_rows,
                cn_m_rows,
                cn_pmi_rows,
            ) = await asyncio.gather(
                _fetch_us_series(US_CPI_INDICATOR_ID),
                _fetch_us_series(US_CORE_CPI_INDICATOR_ID),
                _fetch_us_series(US_CORE_PPI_YOY_ID),
                _fetch_us_series(US_PPI_MOM_ID),
                _fetch_us_series(US_FED_UPPER_ID),
                _fetch_us_series(US_FED_LOWER_ID),
                _fetch_us_series(US_ISM_MFG_PMI_ID),
                _fetch_us_series(US_ISM_SVC_PMI_ID),
                _fetch_cn_table("RPT_ECONOMY_CPI", "REPORT_DATE,NATIONAL_SAME,NATIONAL_SEQUENTIAL"),
                _fetch_cn_table("RPT_ECONOMY_PPI", "REPORT_DATE,BASE_SAME"),
                _fetch_cn_table(
                    "RPT_ECONOMY_CURRENCY_SUPPLY",
                    "REPORT_DATE,BASIC_CURRENCY_SAME,CURRENCY_SAME",
                ),
                _fetch_cn_table("RPT_ECONOMY_PMI", "REPORT_DATE,MAKE_INDEX,NMAKE_INDEX"),
            )

            bundle: dict[str, list[dict[str, Any]]] = {}

            # 1. US_CPI (Headline YoY + Core YoY)
            us_cpi_pts: list[dict[str, Any]] = []
            for d in sorted(us_cpi_map.keys() | us_core_cpi_map.keys()):
                cpi_v = us_cpi_map.get(d)
                core_v = us_core_cpi_map.get(d)
                if cpi_v is None and core_v is None:
                    continue
                parts = [d[:7]]
                if core_v is not None:
                    parts.append(f"核心 CPI {core_v:.1f}%")
                parts.append("美联储目标 2.0%")
                us_cpi_pts.append({"date": d, "month": d[:7], "cpi": cpi_v, "core_cpi": core_v, "note": " · ".join(parts)})
            bundle["US_CPI"] = us_cpi_pts

            # 2. US_PPI (Core PPI YoY + Headline PPI MoM + Core PPI - Core CPI scissors)
            us_ppi_pts: list[dict[str, Any]] = []
            for d in sorted(us_core_ppi_map.keys() | us_ppi_mom_map.keys()):
                yoy_v = us_core_ppi_map.get(d)
                mom_v = us_ppi_mom_map.get(d)
                if yoy_v is None:
                    continue
                core_cpi_v = us_core_cpi_map.get(d)
                scissors = round(yoy_v - core_cpi_v, 2) if core_cpi_v is not None else None
                parts = [d[:7]]
                if mom_v is not None:
                    parts.append(f"环比 {mom_v:+.1f}%")
                if scissors is not None:
                    parts.append(f"核心PPI−CPI {scissors:+.1f}%")
                us_ppi_pts.append(
                    {
                        "date": d,
                        "month": d[:7],
                        "ppi_yoy": yoy_v,
                        "ppi_mom": mom_v,
                        "scissors": scissors,
                        "note": " · ".join(parts),
                    }
                )
            bundle["US_PPI"] = us_ppi_pts

            # 3. CN_CPI (National CPI YoY + MoM)
            cn_cpi_by_date: dict[str, dict[str, Any]] = {}
            for row in cn_cpi_rows:
                d = str(row.get("REPORT_DATE") or "").strip()[:10]
                yoy_v = _safe_float(row.get("NATIONAL_SAME"))
                mom_v = _safe_float(row.get("NATIONAL_SEQUENTIAL"))
                if len(d) == 10 and yoy_v is not None:
                    note = f"{d[:7]} · 环比 {mom_v:+.1f}%" if mom_v is not None else d[:7]
                    cn_cpi_by_date[d] = {
                        "date": d,
                        "month": d[:7],
                        "cpi": round(yoy_v, 2),
                        "mom": round(mom_v, 2) if mom_v is not None else None,
                        "note": note,
                    }
            bundle["CN_CPI"] = [cn_cpi_by_date[k] for k in sorted(cn_cpi_by_date.keys())]

            # 4. CN_PPI (National PPI YoY + PPI-CPI scissors)
            cn_ppi_by_date: dict[str, dict[str, Any]] = {}
            for row in cn_ppi_rows:
                d = str(row.get("REPORT_DATE") or "").strip()[:10]
                yoy_v = _safe_float(row.get("BASE_SAME"))
                if len(d) == 10 and yoy_v is not None:
                    cpi_entry = cn_cpi_by_date.get(d)
                    cpi_v = cpi_entry["cpi"] if cpi_entry else None
                    scissors = round(yoy_v - cpi_v, 2) if cpi_v is not None else None
                    note = (
                        f"{d[:7]} · PPI−CPI 剪刀差 {scissors:+.1f}%"
                        if scissors is not None
                        else d[:7]
                    )
                    cn_ppi_by_date[d] = {
                        "date": d,
                        "month": d[:7],
                        "ppi": round(yoy_v, 2),
                        "scissors": scissors,
                        "note": note,
                    }
            bundle["CN_PPI"] = [cn_ppi_by_date[k] for k in sorted(cn_ppi_by_date.keys())]

            # 5. US_FED_RATE (Fed Funds Target Upper & Lower)
            fed_pts: list[dict[str, Any]] = []
            for d in sorted(us_fed_upper_map.keys() | us_fed_lower_map.keys()):
                up = us_fed_upper_map.get(d)
                lo = us_fed_lower_map.get(d)
                if up is None and lo is None:
                    continue
                if lo is None and up is not None:
                    lo = round(max(0.0, up - 0.25), 2)
                if up is None and lo is not None:
                    up = round(lo + 0.25, 2)
                fed_pts.append(
                    {
                        "date": d,
                        "month": d[:7],
                        "upper": up,
                        "lower": lo,
                        "note": f"{d[:7]} · 目标区间 {lo:.2f}% ~ {up:.2f}%",
                    }
                )
            bundle["US_FED_RATE"] = fed_pts

            # 6. CN_M2 (M2 YoY + M1 YoY + M1-M2 scissors)
            cn_m_by_date: dict[str, dict[str, Any]] = {}
            for row in cn_m_rows:
                d = str(row.get("REPORT_DATE") or "").strip()[:10]
                m2_v = _safe_float(row.get("BASIC_CURRENCY_SAME"))
                m1_v = _safe_float(row.get("CURRENCY_SAME"))
                if len(d) == 10 and m2_v is not None:
                    scissors = round(m1_v - m2_v, 2) if m1_v is not None else None
                    note = (
                        f"{d[:7]} · M1−M2 剪刀差 {scissors:+.1f}%"
                        if scissors is not None
                        else d[:7]
                    )
                    cn_m_by_date[d] = {
                        "date": d,
                        "month": d[:7],
                        "m2": round(m2_v, 2),
                        "m1": round(m1_v, 2) if m1_v is not None else None,
                        "scissors": scissors,
                        "note": note,
                    }
            bundle["CN_M2"] = [cn_m_by_date[k] for k in sorted(cn_m_by_date.keys())]

            # 7. CN_PMI (Manufacturing + Non-Manufacturing PMI)
            cn_pmi_by_date: dict[str, dict[str, Any]] = {}
            for row in cn_pmi_rows:
                d = str(row.get("REPORT_DATE") or "").strip()[:10]
                mfg = _safe_float(row.get("MAKE_INDEX"))
                svc = _safe_float(row.get("NMAKE_INDEX"))
                if len(d) == 10 and mfg is not None:
                    note = (
                        f"{d[:7]} · 非制造业 {svc:.1f} · 荣枯线 50.0"
                        if svc is not None
                        else f"{d[:7]} · 荣枯线 50.0"
                    )
                    cn_pmi_by_date[d] = {
                        "date": d,
                        "month": d[:7],
                        "mfg": round(mfg, 1),
                        "svc": round(svc, 1) if svc is not None else None,
                        "note": note,
                    }
            bundle["CN_PMI"] = [cn_pmi_by_date[k] for k in sorted(cn_pmi_by_date.keys())]

            # 8. US_PMI (ISM Manufacturing + Services PMI)
            us_pmi_pts: list[dict[str, Any]] = []
            for d in sorted(us_ism_mfg_map.keys() | us_ism_svc_map.keys()):
                mfg = us_ism_mfg_map.get(d)
                svc = us_ism_svc_map.get(d)
                if mfg is None and svc is None:
                    continue
                parts = [d[:7]]
                if svc is not None:
                    parts.append(f"服务业 {svc:.1f}")
                parts.append("荣枯线 50.0")
                us_pmi_pts.append(
                    {
                        "date": d,
                        "month": d[:7],
                        "mfg": round(mfg, 1) if mfg is not None else None,
                        "svc": round(svc, 1) if svc is not None else None,
                        "note": " · ".join(parts),
                    }
                )
            bundle["US_PMI"] = us_pmi_pts

            # Preserve previously cached monthly series when individual upstream requests fail
            prev_bundle = self._macro_econ_cache[2] if self._macro_econ_cache else {}
            for key in list(bundle.keys()):
                if not bundle[key] and prev_bundle.get(key):
                    bundle[key] = prev_bundle[key]

            non_empty_count = sum(1 for rows in bundle.values() if rows)
            if non_empty_count == len(bundle) and bundle:
                self._macro_econ_cache = (time.monotonic(), self._macro_econ_ttl, bundle)
                self._schedule_persist_disk_cache()
            elif non_empty_count > 0:
                self._macro_econ_cache = (time.monotonic(), 60.0, bundle)
                self._schedule_persist_disk_cache()
            return bundle

    async def _fetch_sentiment_bundle(
        self,
        force_refresh: bool = False,
        *,
        allow_stale: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """Best-effort fetch of CNN US Fear & Greed and Crypto Fear & Greed (live + 3-year daily history)."""
        now = time.monotonic()
        if not force_refresh and self._sentiment_cache:
            cached_at, cached_gauges, cached_hist = self._sentiment_cache
            if (now - cached_at) < self._sentiment_ttl:
                return cached_gauges, cached_hist
            if allow_stale and (cached_gauges or cached_hist):
                self._schedule_bg_refresh(
                    "sentiment",
                    lambda: self._fetch_sentiment_bundle(force_refresh=True, allow_stale=False),
                )
                return cached_gauges, cached_hist

        async with self._sentiment_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._sentiment_cache
                and (now - self._sentiment_cache[0]) < self._sentiment_ttl
            ):
                return self._sentiment_cache[1], self._sentiment_cache[2]

            client = self._get_http_client()
            gauges: list[dict[str, Any]] = []
            history_map: dict[str, list[dict[str, Any]]] = {}

            async def _get_cnn() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
                start_3y = (datetime.now(timezone.utc).date() - timedelta(days=1095)).isoformat()
                cnn_headers = {
                    "User-Agent": DEFAULT_UA,
                    "Referer": "https://edition.cnn.com/",
                    "Accept": "application/json",
                }
                try:
                    resp = await client.get(f"{CNN_FNG_URL}/{start_3y}", headers=cnn_headers, timeout=6.0)
                    if resp.status_code != 200:
                        resp = await client.get(CNN_FNG_URL, headers=cnn_headers, timeout=6.0)
                    resp.raise_for_status()
                    payload = resp.json() or {}
                    fg = payload.get("fear_and_greed") or {}
                    score = _safe_float(fg.get("score"))
                    raw_hist = (payload.get("fear_and_greed_historical") or {}).get("data") or []
                    by_day: dict[str, dict[str, Any]] = {}
                    for pt in raw_hist:
                        ts_ms = _safe_float(pt.get("x"))
                        val = _safe_float(pt.get("y"))
                        if ts_ms is None or val is None:
                            continue
                        day_str = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                        rating_str = str(pt.get("rating") or "")
                        by_day[day_str] = {
                            "date": day_str,
                            "score": round(val, 1),
                            "status": _translate_fng_rating(rating_str),
                        }
                    hist_points = [by_day[k] for k in sorted(by_day.keys())]

                    if score is None:
                        return None, hist_points
                    prev_close = _safe_float(fg.get("previous_close"))
                    prev_week = _safe_float(fg.get("previous_1_week"))
                    if prev_close is None and len(hist_points) >= 2:
                        prev_close = _safe_float(hist_points[-2].get("score"))
                    if prev_week is None and len(hist_points) >= 6:
                        prev_week = _safe_float(hist_points[-6].get("score"))
                    rating = str(fg.get("rating") or "")
                    sub_parts: list[str] = []
                    if prev_close is not None:
                        sub_parts.append(f"昨收 {round(prev_close)}")
                    if prev_week is not None:
                        sub_parts.append(f"1周前 {round(prev_week)}")
                    gauge: dict[str, Any] = {
                        "id": "CNN_FNG",
                        "badge": "US",
                        "title": "CNN 美股恐慌与贪婪",
                        "score": round(score, 1),
                        "max_score": 100,
                        "status": _translate_fng_rating(rating),
                        "detail": " · ".join(sub_parts) if sub_parts else rating,
                        "delta_label": "较昨",
                    }
                    if prev_close is not None:
                        gauge["prev_score"] = round(prev_close, 1)
                        gauge["delta"] = round(score - prev_close, 1)
                    if prev_week is not None:
                        gauge["week_score"] = round(prev_week, 1)
                        gauge["week_delta"] = round(score - prev_week, 1)
                    return gauge, hist_points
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
                    return None, []

            async def _get_crypto() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
                try:
                    resp = await client.get(CRYPTO_FNG_URL, timeout=6.0)
                    resp.raise_for_status()
                    rows = (resp.json() or {}).get("data") or []
                    if not rows:
                        return None, []

                    by_day: dict[str, dict[str, Any]] = {}
                    for row in rows:
                        ts_sec = _safe_float(row.get("timestamp"))
                        val = _safe_float(row.get("value"))
                        if ts_sec is None or val is None:
                            continue
                        day_str = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%d")
                        cls_str = str(row.get("value_classification") or "")
                        by_day[day_str] = {
                            "date": day_str,
                            "score": round(val, 1),
                            "status": _translate_fng_rating(cls_str),
                        }
                    hist_points = [by_day[k] for k in sorted(by_day.keys())]

                    cur = rows[0]
                    score = _safe_float(cur.get("value"))
                    if score is None:
                        return None, hist_points
                    rating = str(cur.get("value_classification") or "")
                    prev_val = _safe_float(rows[1].get("value")) if len(rows) > 1 else None
                    week_val = _safe_float(rows[7].get("value")) if len(rows) > 7 else None
                    sub_parts = []
                    if prev_val is not None:
                        sub_parts.append(f"昨日 {int(prev_val)}")
                    if week_val is not None:
                        sub_parts.append(f"1周前 {int(week_val)}")
                    sub_parts.append("7×24h 风险偏好")
                    gauge = {
                        "id": "CRYPTO_FNG",
                        "badge": "BTC",
                        "title": "加密市场恐慌与贪婪",
                        "score": round(score, 1),
                        "max_score": 100,
                        "status": _translate_fng_rating(rating),
                        "detail": " · ".join(sub_parts),
                        "delta_label": "较昨",
                    }
                    if prev_val is not None:
                        gauge["prev_score"] = round(prev_val, 1)
                        gauge["delta"] = round(score - prev_val, 1)
                    if week_val is not None:
                        gauge["week_score"] = round(week_val, 1)
                        gauge["week_delta"] = round(score - week_val, 1)
                    return gauge, hist_points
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
                    return None, []

            (cnn, cnn_hist), (crypto, crypto_hist) = await asyncio.gather(_get_cnn(), _get_crypto())
            prev_gauges = {g["id"]: g for g in (self._sentiment_cache[1] if self._sentiment_cache else [])}
            prev_hist = self._sentiment_cache[2] if self._sentiment_cache else {}

            if cnn:
                gauges.append(cnn)
            elif "CNN_FNG" in prev_gauges:
                gauges.append(prev_gauges["CNN_FNG"])
            if cnn_hist:
                history_map["CNN_FNG"] = cnn_hist
            elif prev_hist.get("CNN_FNG"):
                history_map["CNN_FNG"] = prev_hist["CNN_FNG"]

            if crypto:
                gauges.append(crypto)
            elif "CRYPTO_FNG" in prev_gauges:
                gauges.append(prev_gauges["CRYPTO_FNG"])
            if crypto_hist:
                history_map["CRYPTO_FNG"] = crypto_hist
            elif prev_hist.get("CRYPTO_FNG"):
                history_map["CRYPTO_FNG"] = prev_hist["CRYPTO_FNG"]

            if gauges or history_map:
                self._sentiment_cache = (time.monotonic(), gauges, history_map)
                self._schedule_persist_disk_cache()
            return gauges, history_map

    async def _fetch_live_quotes_sina_and_bonds(
        self, client: httpx.AsyncClient
    ) -> dict[str, dict[str, Any]]:
        """Fast 2-request fallback: 1 Sina batch call for 32 assets + 1 Eastmoney datacenter call for US10Y/CN10Y."""
        sina_codes = [a.sina_quote for a in GLOBAL_MARKET_ASSETS if a.sina_quote]
        by_secid: dict[str, dict[str, Any]] = {}

        async def _get_sina() -> dict[str, dict[str, Any]]:
            if not sina_codes:
                return {}
            try:
                resp = await client.get(
                    SINA_HQ_URL + ",".join(sina_codes),
                    headers=SINA_HEADERS,
                )
                resp.raise_for_status()
                return _parse_sina_batch_quotes(resp.text)
            except Exception:
                return {}

        async def _get_bond_yields() -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            t_map = await self._fetch_treasury_yield_daily(client, limit=10)
            for asset_id in ("US10Y", "CN10Y"):
                bars = t_map.get(asset_id) or []
                if not bars:
                    continue
                spec = ASSETS_BY_ID[asset_id]
                last_b = bars[-1]
                prev_b = bars[-2] if len(bars) >= 2 else None
                chg = round(last_b.close - prev_b.close, 4) if prev_b else 0.0
                chg_pct = round(chg / prev_b.close * 100.0, 2) if (prev_b and prev_b.close != 0) else 0.0
                out[spec.secid] = {
                    "price": last_b.close,
                    "change": chg,
                    "change_pct": chg_pct,
                    "high": last_b.high,
                    "low": last_b.low,
                    "open": last_b.open,
                    "prev_close": prev_b.close if prev_b else last_b.close,
                }
            return out

        sina_map, bond_map = await asyncio.gather(_get_sina(), _get_bond_yields())
        if not sina_map:
            return {}
        by_secid.update(sina_map)
        by_secid.update(bond_map)
        return by_secid

    async def _fetch_live_quotes_eastmoney_stock_get(
        self, client: httpx.AsyncClient, specs: list[GlobalAssetSpec] | None = None
    ) -> dict[str, dict[str, Any]]:
        """Fallback live quote fetcher via Eastmoney single-asset `stock/get`."""
        target_specs = specs if specs is not None else list(GLOBAL_MARKET_ASSETS)
        sem = asyncio.Semaphore(4)
        by_secid: dict[str, dict[str, Any]] = {}

        async def _one(spec: GlobalAssetSpec) -> None:
            async with sem:
                try:
                    resp = await client.get(
                        EASTMONEY_STOCK_GET_URL,
                        params={
                            "fltt": 2,
                            "invt": 2,
                            "secid": spec.secid,
                            "fields": "f43,f44,f45,f46,f57,f58,f60,f169,f170",
                        },
                    )
                    resp.raise_for_status()
                    data = (resp.json() or {}).get("data") or {}
                    price = _safe_float(data.get("f43"))
                    if price is None:
                        return
                    by_secid[spec.secid] = {
                        "price": price,
                        "high": _safe_float(data.get("f44")),
                        "low": _safe_float(data.get("f45")),
                        "open": _safe_float(data.get("f46")),
                        "prev_close": _safe_float(data.get("f60")),
                        "change": _safe_float(data.get("f169")),
                        "change_pct": _safe_float(data.get("f170")),
                    }
                except Exception:
                    return

        await asyncio.gather(*(_one(a) for a in target_specs))
        return by_secid

    async def _fetch_live_quotes_yahoo(
        self, client: httpx.AsyncClient
    ) -> dict[str, dict[str, Any]]:
        """Cross-provider live quote fallback via Yahoo Finance `/v8/finance/chart`."""
        sem = asyncio.Semaphore(3)
        by_secid: dict[str, dict[str, Any]] = {}

        async def _one(spec: GlobalAssetSpec) -> None:
            if not spec.yahoo_symbol:
                return
            async with sem:
                try:
                    resp = await client.get(
                        f"{YAHOO_CHART_URL}/{spec.yahoo_symbol}",
                        params={"range": "5d", "interval": "1d"},
                    )
                    resp.raise_for_status()
                    results = ((resp.json() or {}).get("chart") or {}).get("result") or []
                    if not results:
                        return
                    res0 = results[0] or {}
                    meta = res0.get("meta") or {}
                    price = _safe_float(meta.get("regularMarketPrice"))
                    if price is None:
                        return
                    prev_close = _safe_float(meta.get("chartPreviousClose")) or _safe_float(
                        meta.get("previousClose")
                    )
                    quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0] or {}
                    closes = [v for v in (quotes.get("close") or []) if _safe_float(v) is not None]
                    if prev_close is None and len(closes) >= 2:
                        prev_close = _safe_float(closes[-2])
                    chg = (price - prev_close) if prev_close is not None else None
                    chg_pct = (
                        (chg / prev_close * 100.0)
                        if (chg is not None and prev_close and prev_close != 0)
                        else None
                    )
                    opens = [v for v in (quotes.get("open") or []) if _safe_float(v) is not None]
                    by_secid[spec.secid] = {
                        "price": price,
                        "change": round(chg, spec.decimals + 1) if chg is not None else None,
                        "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
                        "high": _safe_float(meta.get("regularMarketDayHigh")),
                        "low": _safe_float(meta.get("regularMarketDayLow")),
                        "open": _safe_float(opens[-1]) if opens else None,
                        "prev_close": prev_close,
                    }
                except Exception:
                    return

        await asyncio.gather(*(_one(a) for a in GLOBAL_MARKET_ASSETS))
        return by_secid

    async def _fetch_live_quotes_jin10(self) -> dict[str, dict[str, Any]]:
        """Cross-provider live quote fallback via Jin10 MCP for mapped indices/commodities/FX."""
        svc = self._jin10_service
        if svc is None or not svc.is_ready():
            return {}
        code_to_spec: dict[str, GlobalAssetSpec] = {}
        for spec in GLOBAL_MARKET_ASSETS:
            jcode = spec.jin10_code or GLOBAL_ASSET_JIN10_MAP.get(spec.id)
            if jcode:
                code_to_spec[jcode.upper()] = spec
        if not code_to_spec:
            return {}
        try:
            quotes = await svc.get_quotes_batch(list(code_to_spec.keys()))
        except Exception:
            return {}
        by_secid: dict[str, dict[str, Any]] = {}
        for q in quotes:
            jcode = str(q.get("code") or "").upper()
            spec = code_to_spec.get(jcode)
            price = _safe_float(q.get("close"))
            if spec is None or price is None:
                continue
            chg = _safe_float(q.get("ups_price"))
            chg_pct = _safe_float(q.get("ups_percent"))
            prev_close = (price - chg) if chg is not None else None
            by_secid[spec.secid] = {
                "price": price,
                "change": round(chg, spec.decimals + 1) if chg is not None else None,
                "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
                "high": _safe_float(q.get("high")),
                "low": _safe_float(q.get("low")),
                "open": _safe_float(q.get("open")),
                "prev_close": round(prev_close, spec.decimals + 1) if prev_close is not None else None,
            }
        return by_secid

    async def _fetch_live_quotes(
        self,
        force_refresh: bool = False,
        *,
        allow_stale: bool = False,
    ) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._quote_cache:
            if (now - self._quote_cache[0]) < self._quote_ttl:
                return self._quote_cache[1]
            if allow_stale and self._quote_cache[1]:
                self._schedule_bg_refresh(
                    "quotes",
                    lambda: self._fetch_live_quotes(force_refresh=True, allow_stale=False),
                )
                return self._quote_cache[1]

        async with self._quote_lock:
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
            client = self._get_http_client()
            primary_exc: Exception | None = None
            # Tier 1: Eastmoney batch `ulist.np/get` (skipped during WAF cooldown)
            if now >= self._eastmoney_ulist_blocked_until:
                try:
                    resp = await client.get(EASTMONEY_QUOTE_URL, params=params, timeout=10.0)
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
                    if by_secid:
                        self._last_quote_source = "eastmoney"
                        self._quote_cache = (time.monotonic(), by_secid)
                        self._schedule_persist_disk_cache()
                        return by_secid
                except Exception as exc:
                    primary_exc = exc
                    if _is_eastmoney_block_error(exc):
                        self._eastmoney_ulist_blocked_until = time.monotonic() + self._cooldown_seconds

            # Tier 2: Single-batch Sina HQ + Eastmoney datacenter treasury yields (2 requests total, no Eastmoney burst)
            fallback_sina = await self._fetch_live_quotes_sina_and_bonds(client)
            if fallback_sina:
                self._last_quote_source = "sina_fallback"
                self._quote_cache = (time.monotonic(), fallback_sina)
                self._schedule_persist_disk_cache()
                return fallback_sina

            # Tier 3: Eastmoney single-asset `stock/get`
            fallback_em = await self._fetch_live_quotes_eastmoney_stock_get(client)
            if fallback_em:
                self._last_quote_source = "eastmoney_stock"
                self._quote_cache = (time.monotonic(), fallback_em)
                self._schedule_persist_disk_cache()
                return fallback_em

            # Tier 4: Cross-provider Yahoo Finance fallback
            fallback_yf = await self._fetch_live_quotes_yahoo(client)
            if fallback_yf:
                self._last_quote_source = "yahoo"
                self._quote_cache = (time.monotonic(), fallback_yf)
                self._schedule_persist_disk_cache()
                return fallback_yf

            # Tier 4.5: Jin10 MCP cross-provider fallback (zero quota consumed when Tiers 1-4 succeed)
            fallback_jin10 = await self._fetch_live_quotes_jin10()
            if fallback_jin10:
                self._last_quote_source = "jin10_mcp"
                self._quote_cache = (time.monotonic(), fallback_jin10)
                self._schedule_persist_disk_cache()
                return fallback_jin10

            # Tier 5: Stale cache fallback before failing
            if self._quote_cache and self._quote_cache[1]:
                self._last_quote_source = "stale_cache"
                return self._quote_cache[1]

            err = primary_exc or RuntimeError("无法从任何行情源获取全球市场实时行情")
            if self._ops_log is not None:
                self._ops_log.safe_record_api_error(
                    source="eastmoney",
                    endpoint=EASTMONEY_QUOTE_URL,
                    method="GET",
                    status_code=getattr(getattr(err, "response", None), "status_code", None),
                    error_type=type(err).__name__,
                    message=str(err),
                )
            raise err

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

    async def _fetch_treasury_yield_daily(
        self, client: httpx.AsyncClient, limit: int = 800
    ) -> dict[str, list[Bar]]:
        """Fetch CN10Y & US10Y daily yield history from Eastmoney datacenter (`RPTA_WEB_TREASURYYIELD`)."""
        try:
            resp = await client.get(
                EASTMONEY_US_MACRO_URL,
                params={
                    "reportName": "RPTA_WEB_TREASURYYIELD",
                    "columns": "SOLAR_DATE,EMM00166466,EMG00001310",
                    "pageNumber": 1,
                    "pageSize": min(max(limit, 100), 800),
                    "sortColumns": "SOLAR_DATE",
                    "sortTypes": -1,
                },
            )
            resp.raise_for_status()
            rows = ((resp.json() or {}).get("result") or {}).get("data") or []
        except Exception:
            return {}

        out: dict[str, dict[str, Bar]] = {"CN10Y": {}, "US10Y": {}}
        spec_cn = ASSETS_BY_ID["CN10Y"]
        spec_us = ASSETS_BY_ID["US10Y"]
        for row in rows:
            d_str = str(row.get("SOLAR_DATE") or "").strip()[:10]
            if len(d_str) != 10:
                continue
            try:
                dt_utc = datetime.strptime(d_str, "%Y-%m-%d").replace(
                    hour=15, minute=0, tzinfo=SHANGHAI_TZ
                ).astimezone(timezone.utc)
            except ValueError:
                continue
            cn_val = _safe_float(row.get("EMM00166466"))
            if cn_val is not None:
                out["CN10Y"][d_str] = Bar(
                    symbol=spec_cn.code,
                    market=spec_cn.market,
                    period=Period.DAY,
                    timestamp=dt_utc,
                    open=cn_val,
                    high=cn_val,
                    low=cn_val,
                    close=cn_val,
                    volume=0,
                    raw_volume=0,
                    turnover=0.0,
                )
            us_val = _safe_float(row.get("EMG00001310"))
            if us_val is not None:
                out["US10Y"][d_str] = Bar(
                    symbol=spec_us.code,
                    market=spec_us.market,
                    period=Period.DAY,
                    timestamp=dt_utc,
                    open=us_val,
                    high=us_val,
                    low=us_val,
                    close=us_val,
                    volume=0,
                    raw_volume=0,
                    turnover=0.0,
                )
        return {
            k: [by_d[d] for d in sorted(by_d.keys())]
            for k, by_d in out.items()
            if by_d
        }

    async def _fetch_fallback_kline_bars(
        self,
        client: httpx.AsyncClient,
        spec: GlobalAssetSpec,
        *,
        period_key: str,
        period_enum: Period,
        limit: int,
        treasury_cache: dict[str, list[Bar]] | None = None,
    ) -> list[Bar]:
        """Fallback multi-period K-line fetcher prioritizing domestic zero-429 feeds (Tencent, Sina, EM datacenter), then Yahoo."""
        if period_key == "day":
            # 1) CN10Y & US10Y daily yields via Eastmoney datacenter `RPTA_WEB_TREASURYYIELD`
            if spec.id in ("CN10Y", "US10Y"):
                t_map = treasury_cache if treasury_cache is not None else await self._fetch_treasury_yield_daily(client, limit=limit)
                bars = t_map.get(spec.id) or []
                if bars:
                    return bars[-limit:]

            # 2) CN / HK / US indices & ETFs via Tencent `fqkline` / `usfqkline` (fast, zero 429)
            if spec.tencent_symbol:
                tc_url = TENCENT_US_KLINE_URL if spec.tencent_symbol.startswith("us") else TENCENT_KLINE_URL
                try:
                    resp = await client.get(
                        tc_url,
                        params={"param": f"{spec.tencent_symbol},day,,,{min(limit, 640)},qfq"},
                    )
                    resp.raise_for_status()
                    bars = _parse_tencent_kline_bars(resp.json() or {}, spec.tencent_symbol, spec, period_enum)
                    if bars:
                        return bars[-limit:]
                except Exception:
                    pass

            # 3) Commodities (`fut:*`) and FX (`fx:*`) via Sina Finance (fast, zero 429, true spot XAU/XAG)
            if spec.sina_kline:
                kind, _, sym = spec.sina_kline.partition(":")
                try:
                    if kind == "fut":
                        resp = await client.get(SINA_FUTURES_DAILY_URL, params={"symbol": sym}, headers=SINA_HEADERS)
                        resp.raise_for_status()
                        bars = _parse_sina_futures_daily_bars(resp.text, spec)
                        if bars:
                            return bars[-limit:]
                    elif kind == "fx":
                        resp = await client.get(SINA_FOREX_DAILY_URL, params={"symbol": sym}, headers=SINA_HEADERS)
                        resp.raise_for_status()
                        bars = _parse_sina_forex_daily_bars(resp.text, spec)
                        if bars:
                            return bars[-limit:]
                except Exception:
                    pass

            # 4) Yahoo Finance fallback (used primarily for APAC/EU indices or if domestic source failed)
            if spec.yahoo_symbol:
                try:
                    resp = await client.get(
                        f"{YAHOO_CHART_URL}/{spec.yahoo_symbol}",
                        params={"range": "3y", "interval": "1d"},
                    )
                    resp.raise_for_status()
                    bars = _parse_yahoo_chart_bars(resp.json() or {}, spec, period_enum)
                    if bars:
                        return bars[-limit:]
                except Exception:
                    pass
            return []

        # Intraday fallback (`1h` / `5m` / `1m`)
        # 1) Domestic Sina intraday (`1h` / `5m`) for CN, US, and FX
        if period_key in ("1h", "5m") and spec.sina_kline:
            kind, _, sym = spec.sina_kline.partition(":")
            scale = "60" if period_key == "1h" else "5"
            try:
                if kind == "cn":
                    resp = await client.get(
                        SINA_CN_MIN_URL,
                        params={"symbol": sym, "scale": scale, "ma": "no", "datalen": min(limit, 500)},
                        headers=SINA_HEADERS,
                    )
                    resp.raise_for_status()
                    bars = _parse_sina_intraday_bars(resp.text, spec, period_enum)
                    if bars:
                        return bars[-limit:]
                elif kind == "us":
                    resp = await client.get(
                        SINA_US_MIN_URL,
                        params={"symbol": sym, "type": scale},
                        headers=SINA_HEADERS,
                    )
                    resp.raise_for_status()
                    # Sina US_MinKService timestamps are in America/New_York local time
                    bars = _parse_sina_intraday_bars(resp.text, spec, period_enum, source_tz=NEW_YORK_TZ)
                    if bars:
                        return bars[-limit:]
                elif kind == "fx":
                    resp = await client.get(
                        SINA_FOREX_MIN_URL,
                        params={"symbol": sym, "scale": scale, "datalen": min(limit, 500)},
                        headers=SINA_HEADERS,
                    )
                    resp.raise_for_status()
                    bars = _parse_sina_intraday_bars(resp.text, spec, period_enum)
                    if bars:
                        return bars[-limit:]
            except Exception:
                pass

        # 2) Intraday 1m via Eastmoney `trends2/get` (unaffected by `kline/get` WAF across CN/HK/US/APAC/EU/FX/Commodities)
        if period_key == "1m":
            try:
                resp = await client.get(
                    EASTMONEY_TRENDS_URL,
                    params={
                        "secid": spec.secid,
                        "fields1": "f1,f2,f3",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57",
                    },
                )
                resp.raise_for_status()
                bars = _parse_eastmoney_trends_bars(resp.json() or {}, spec)
                if bars:
                    return bars[-limit:]
            except Exception:
                pass

        # 3) Yahoo Finance intraday fallback
        if spec.yahoo_symbol:
            yahoo_params = {
                "1h": {"range": "3mo", "interval": "1h"},
                "5m": {"range": "5d", "interval": "5m"},
                "1m": {"range": "1d", "interval": "1m"},
            }.get(period_key)
            if yahoo_params:
                try:
                    resp = await client.get(
                        f"{YAHOO_CHART_URL}/{spec.yahoo_symbol}",
                        params=yahoo_params,
                    )
                    resp.raise_for_status()
                    bars = _parse_yahoo_chart_bars(resp.json() or {}, spec, period_enum)
                    if bars:
                        return bars[-limit:]
                except Exception:
                    pass
        return []

    async def _ensure_daily_history(
        self,
        force_refresh: bool = False,
        *,
        allow_stale: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        now = time.monotonic()
        if not force_refresh and self._daily_cache:
            if (now - self._daily_cache[0]) < self._daily_ttl:
                return self._daily_cache[1]
            if allow_stale and any(bool(v) for v in self._daily_cache[1].values()):
                self._schedule_bg_refresh(
                    "daily",
                    lambda: self._ensure_daily_history(force_refresh=True, allow_stale=False),
                )
                return self._daily_cache[1]

        async with self._daily_lock:
            now = time.monotonic()
            if not force_refresh and self._daily_cache and (now - self._daily_cache[0]) < self._daily_ttl:
                return self._daily_cache[1]

            client = self._get_http_client()
            sem = asyncio.Semaphore(8)
            history_map: dict[str, list[dict[str, Any]]] = {}
            treasury_lock = asyncio.Lock()
            treasury_state: dict[str, Any] = {"loaded": False, "data": {}}

            async def _get_treasury_map() -> dict[str, list[Bar]]:
                if treasury_state["loaded"]:
                    return treasury_state["data"]
                async with treasury_lock:
                    if not treasury_state["loaded"]:
                        treasury_state["data"] = await self._fetch_treasury_yield_daily(client, limit=800)
                        treasury_state["loaded"] = True
                    return treasury_state["data"]

            async def _fetch_one(spec: GlobalAssetSpec) -> None:
                async with sem:
                    raw_rows: list[str] = []
                    if time.monotonic() >= self._eastmoney_kline_blocked_until:
                        try:
                            raw_rows = await self._fetch_raw_kline(client, spec, klt=101, limit=800)
                        except Exception as exc:
                            if _is_eastmoney_block_error(exc):
                                self._eastmoney_kline_blocked_until = time.monotonic() + self._cooldown_seconds

                    if raw_rows:
                        bars = _parse_eastmoney_kline_rows(raw_rows, spec, Period.DAY)
                        if bars:
                            history_map[spec.id] = _bars_to_daily_rows(bars, spec)
                            return

                    t_cache = await _get_treasury_map() if spec.id in ("CN10Y", "US10Y") else None
                    fb_bars = await self._fetch_fallback_kline_bars(
                        client,
                        spec,
                        period_key="day",
                        period_enum=Period.DAY,
                        limit=800,
                        treasury_cache=t_cache,
                    )
                    history_map[spec.id] = _bars_to_daily_rows(fb_bars, spec) if fb_bars else []

            await asyncio.gather(*(_fetch_one(a) for a in GLOBAL_MARKET_ASSETS))

            prev_daily = self._daily_cache[1] if self._daily_cache else {}
            for spec in GLOBAL_MARKET_ASSETS:
                if not history_map.get(spec.id) and prev_daily.get(spec.id):
                    history_map[spec.id] = prev_daily[spec.id]

            has_any_bars = any(bool(v) for v in history_map.values())
            if has_any_bars:
                self._daily_cache = (time.monotonic(), history_map)
                self._schedule_persist_disk_cache()
                return history_map
            if self._daily_cache and any(bool(v) for v in self._daily_cache[1].values()):
                return self._daily_cache[1]
            return history_map

    @staticmethod
    def _collect_available_dates(daily_map: dict[str, list[dict[str, Any]]]) -> list[str]:
        date_set: set[str] = set()
        for rows in daily_map.values():
            for r in rows:
                date_set.add(r["date"])
        return sorted(date_set)

    @staticmethod
    def _build_historical_items(
        daily_map: dict[str, list[dict[str, Any]]],
        target_date: str,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for spec in GLOBAL_MARKET_ASSETS:
            hist = daily_map.get(spec.id) or []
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
        return items

    @staticmethod
    def _build_live_items(
        live_map: dict[str, dict[str, Any]],
        daily_map: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for spec in GLOBAL_MARKET_ASSETS:
            hist = daily_map.get(spec.id) or []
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
        return items

    @staticmethod
    def _compute_macro_ratios(
        items: list[dict[str, Any]],
        *,
        daily_map: dict[str, list[dict[str, Any]]] | None = None,
        target_date: str | None = None,
    ) -> list[dict[str, Any]]:
        item_by_id = {it["id"]: it for it in items}
        dmap = daily_map or {}

        def _hist_close_on_or_before(asset_id: str, cutoff: str) -> float | None:
            rows = dmap.get(asset_id) or []
            picked: float | None = None
            for r in rows:
                d = str(r.get("date") or "")[:10]
                if d <= cutoff:
                    c = _safe_float(r.get("close"))
                    if c is not None:
                        picked = c
                else:
                    break
            return picked

        def _ref_week_cutoff(asset_ids: tuple[str, ...]) -> str | None:
            ref = target_date
            if not ref:
                dates = [
                    str(item_by_id[aid].get("actual_date") or "")[:10]
                    for aid in asset_ids
                    if aid in item_by_id and item_by_id[aid].get("actual_date")
                ]
                ref = max(dates) if dates else datetime.now(timezone.utc).date().isoformat()
            try:
                return (datetime.strptime(ref[:10], "%Y-%m-%d").date() - timedelta(days=7)).isoformat()
            except ValueError:
                return None

        delta_label = "较上日" if target_date else "较昨"
        macro_ratios: list[dict[str, Any]] = []

        xau_it = item_by_id.get("XAU") or {}
        xag_it = item_by_id.get("XAG") or {}
        xau_p = xau_it.get("price")
        xag_p = xag_it.get("price")
        if xau_p and xag_p and xag_p > 0:
            gsr = round(xau_p / xag_p, 2)
            gsr_status = "白银偏低估/偏避险" if gsr >= 85 else ("白银强势/牛市高潮" if gsr <= 65 else "历史中性区间")
            gsr_card: dict[str, Any] = {
                "id": "GOLD_SILVER_RATIO",
                "badge": "AU/AG",
                "title": "金银比 (伦敦金 ÷ 伦敦银)",
                "value": f"{gsr:.1f}",
                "status": gsr_status,
                "detail": f"金 {xau_p:.0f} / 银 {xag_p:.2f} · 历史中枢 65~80",
            }
            prev_xau = xau_it.get("prev_close")
            prev_xag = xag_it.get("prev_close")
            if prev_xau and prev_xag and prev_xag > 0:
                prev_gsr = round(prev_xau / prev_xag, 2)
                d_gsr = round(gsr - prev_gsr, 1)
                gsr_card["delta"] = d_gsr
                gsr_card["delta_label"] = delta_label
                gsr_card["delta_text"] = "持平" if abs(d_gsr) < 0.05 else f"{d_gsr:+.1f}"
                gsr_card["prev_value"] = f"{prev_gsr:.1f}"
            week_cutoff = _ref_week_cutoff(("XAU", "XAG"))
            if week_cutoff and dmap:
                w_xau = _hist_close_on_or_before("XAU", week_cutoff)
                w_xag = _hist_close_on_or_before("XAG", week_cutoff)
                if w_xau and w_xag and w_xag > 0:
                    w_gsr = round(w_xau / w_xag, 2)
                    wd = round(gsr - w_gsr, 1)
                    gsr_card["week_delta"] = wd
                    gsr_card["week_delta_text"] = "持平" if abs(wd) < 0.05 else f"{wd:+.1f}"
            macro_ratios.append(gsr_card)

        us10_it = item_by_id.get("US10Y") or {}
        cn10_it = item_by_id.get("CN10Y") or {}
        us10_p = us10_it.get("price")
        cn10_p = cn10_it.get("price")
        if us10_p is not None and cn10_p is not None:
            spread = round(us10_p - cn10_p, 3)
            spread_status = "美债显著高息" if spread >= 2.5 else ("利差收窄利好人民币" if spread <= 1.2 else "中高位利差")
            spread_card: dict[str, Any] = {
                "id": "US_CN_SPREAD",
                "badge": "10Y",
                "title": "中美 10 年期国债利差",
                "value": f"{spread:+.2f}%",
                "status": spread_status,
                "detail": f"美债 {us10_p:.2f}% − 中债 {cn10_p:.2f}%",
            }
            prev_us10 = us10_it.get("prev_close")
            prev_cn10 = cn10_it.get("prev_close")
            if prev_us10 is not None and prev_cn10 is not None:
                prev_spread = round(prev_us10 - prev_cn10, 3)
                d_bp = round((spread - prev_spread) * 100.0)
                spread_card["delta"] = d_bp
                spread_card["delta_label"] = delta_label
                spread_card["delta_text"] = "持平" if d_bp == 0 else f"{d_bp:+d}bp"
                spread_card["prev_value"] = f"{prev_spread:+.2f}%"
            week_cutoff = _ref_week_cutoff(("US10Y", "CN10Y"))
            if week_cutoff and dmap:
                w_us10 = _hist_close_on_or_before("US10Y", week_cutoff)
                w_cn10 = _hist_close_on_or_before("CN10Y", week_cutoff)
                if w_us10 is not None and w_cn10 is not None:
                    w_spread = round(w_us10 - w_cn10, 3)
                    w_bp = round((spread - w_spread) * 100.0)
                    spread_card["week_delta"] = w_bp
                    spread_card["week_delta_text"] = "持平" if w_bp == 0 else f"{w_bp:+d}bp"
            macro_ratios.append(spread_card)
        return macro_ratios

    @staticmethod
    def _build_historical_sentiment_gauges(
        sent_hist: dict[str, list[dict[str, Any]]],
        target_date: str,
    ) -> list[dict[str, Any]]:
        sentiment_gauges: list[dict[str, Any]] = []
        for gid, badge, title in (
            ("CNN_FNG", "US", "CNN 美股恐慌与贪婪"),
            ("CRYPTO_FNG", "BTC", "加密市场恐慌与贪婪"),
        ):
            pts = [p for p in (sent_hist.get(gid) or []) if p["date"] <= target_date]
            if pts:
                last_pt = pts[-1]
                cur_score = float(last_pt["score"])
                prev_pt = pts[-2] if len(pts) >= 2 else None
                week_pt: dict[str, Any] | None = None
                try:
                    w_cutoff = (
                        datetime.strptime(str(last_pt["date"])[:10], "%Y-%m-%d").date()
                        - timedelta(days=7)
                    ).isoformat()
                    for p in reversed(pts[:-1]):
                        if str(p["date"])[:10] <= w_cutoff:
                            week_pt = p
                            break
                except ValueError:
                    week_pt = None
                gauge: dict[str, Any] = {
                    "id": gid,
                    "badge": badge,
                    "title": title,
                    "score": last_pt["score"],
                    "max_score": 100,
                    "status": last_pt["status"],
                    "detail": f"截至 {last_pt['date']} 历史读数",
                    "delta_label": "较上日",
                }
                if prev_pt is not None:
                    prev_s = float(prev_pt["score"])
                    gauge["prev_score"] = round(prev_s, 1)
                    gauge["delta"] = round(cur_score - prev_s, 1)
                if week_pt is not None:
                    week_s = float(week_pt["score"])
                    gauge["week_score"] = round(week_s, 1)
                    gauge["week_delta"] = round(cur_score - week_s, 1)
                sentiment_gauges.append(gauge)
        return sentiment_gauges

    @staticmethod
    def _build_macro_economy_cards(
        macro_bundle: dict[str, list[dict[str, Any]]],
        target_date: str | None,
    ) -> list[dict[str, Any]]:
        def _latest_pair(
            key: str, required_field: str | None = None
        ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            pts = macro_bundle.get(key) or []
            matched = [
                p
                for p in pts
                if (not target_date or p["date"] <= target_date)
                and (required_field is None or p.get(required_field) is not None)
            ]
            if not matched:
                return None, None
            return matched[-1], (matched[-2] if len(matched) >= 2 else None)

        def _attach_pct_delta(
            card: dict[str, Any],
            cur_val: float,
            prev_pt: dict[str, Any] | None,
            field: str,
            *,
            label: str = "较上月",
            unit: str = "%",
            decimals: int = 1,
        ) -> dict[str, Any]:
            if prev_pt is None or prev_pt.get(field) is None:
                return card
            prev_val = float(prev_pt[field])
            diff = round(cur_val - prev_val, decimals + 1)
            eps = 0.05 if decimals <= 1 else 0.005
            card["delta"] = round(diff, decimals)
            card["delta_label"] = label
            card["delta_text"] = "持平" if abs(diff) < eps else f"{diff:+.{decimals}f}{unit}"
            card["prev_value"] = f"{prev_val:.{decimals}f}{unit}"
            return card

        macro_economy: list[dict[str, Any]] = []

        # 1. US CPI YoY
        p_uscpi, prev_uscpi = _latest_pair("US_CPI", "cpi")
        if p_uscpi:
            v = float(p_uscpi["cpi"])
            core = p_uscpi.get("core_cpi")
            st = "通胀偏高 (>3%)" if v >= 3.0 else ("温和高于目标" if v > 2.2 else "接近 2% 目标")
            detail = f"核心 {float(core):.1f}% · {p_uscpi['month']} · 目标 2.0%" if core is not None else f"{p_uscpi['month']} · 目标 2.0%"
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "US_CPI", "badge": "US CPI", "title": "美国 CPI 同比 (美元通胀)", "value": f"{v:.1f}%", "status": st, "detail": detail},
                    v,
                    prev_uscpi,
                    "cpi",
                )
            )

        # 2. US PPI (Core YoY + MoM + Core PPI - Core CPI scissors)
        p_usppi, prev_usppi = _latest_pair("US_PPI", "ppi_yoy")
        if p_usppi:
            v = float(p_usppi["ppi_yoy"])
            mom = p_usppi.get("ppi_mom")
            sc = p_usppi.get("scissors")
            if sc is None:
                p_usppi_sc, _ = _latest_pair("US_PPI", "scissors")
                if p_usppi_sc is not None:
                    sc = p_usppi_sc.get("scissors")
            st = "上游通胀高企" if v >= 3.0 else ("温和上行" if v > 0 else "生产端通缩")
            detail_parts: list[str] = []
            if sc is not None:
                detail_parts.append(f"PPI−CPI {float(sc):+.1f}%")
            if mom is not None:
                detail_parts.append(f"环比 {float(mom):+.1f}%")
            detail_parts.append(str(p_usppi["month"]))
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "US_PPI", "badge": "US PPI", "title": "美国核心 PPI 同比", "value": f"{v:.1f}%", "status": st, "detail": " · ".join(detail_parts)},
                    v,
                    prev_usppi,
                    "ppi_yoy",
                )
            )

        # 3. CN CPI YoY
        p_cncpi, prev_cncpi = _latest_pair("CN_CPI", "cpi")
        if p_cncpi:
            v = float(p_cncpi["cpi"])
            mom = p_cncpi.get("mom")
            st = "通胀偏热" if v >= 3.0 else ("温和通胀" if v >= 1.0 else ("低通胀区间" if v >= 0 else "通缩压力"))
            detail = f"环比 {float(mom):+.1f}% · {p_cncpi['month']}" if mom is not None else str(p_cncpi["month"])
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "CN_CPI", "badge": "CN CPI", "title": "中国 CPI 同比", "value": f"{v:.1f}%", "status": st, "detail": detail},
                    v,
                    prev_cncpi,
                    "cpi",
                )
            )

        # 4. CN PPI YoY
        p_cnppi, prev_cnppi = _latest_pair("CN_PPI", "ppi")
        if p_cnppi:
            v = float(p_cnppi["ppi"])
            sc = p_cnppi.get("scissors")
            st = "上游涨价景气" if v >= 3.0 else ("温和扩张" if v > 0 else "工业品通缩")
            detail = f"PPI−CPI {float(sc):+.1f}% · {p_cnppi['month']}" if sc is not None else str(p_cnppi["month"])
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "CN_PPI", "badge": "CN PPI", "title": "中国 PPI 同比", "value": f"{v:.1f}%", "status": st, "detail": detail},
                    v,
                    prev_cnppi,
                    "ppi",
                )
            )

        # 5. US Fed Funds Target Rate
        p_fed, prev_fed = _latest_pair("US_FED_RATE", "upper")
        if p_fed:
            up = float(p_fed["upper"])
            lo = float(p_fed["lower"])
            st = "高利率紧缩区" if up >= 4.5 else ("中性偏紧区" if up >= 3.0 else "宽松低利率区")
            fed_card: dict[str, Any] = {
                "id": "US_FED_RATE",
                "badge": "FED",
                "title": "美联储联邦基金目标利率",
                "value": f"{lo:.2f}~{up:.2f}%",
                "status": st,
                "detail": f"上限 {up:.2f}% · {p_fed['month']}",
            }
            if prev_fed is not None and prev_fed.get("upper") is not None:
                prev_up = float(prev_fed["upper"])
                prev_lo = float(prev_fed.get("lower", max(0.0, prev_up - 0.25)))
                bp = round((up - prev_up) * 100.0)
                fed_card["delta"] = bp
                fed_card["delta_label"] = "较上期"
                fed_card["delta_text"] = "维持不变" if bp == 0 else f"{bp:+d}bp"
                fed_card["prev_value"] = f"{prev_lo:.2f}~{prev_up:.2f}%"
            macro_economy.append(fed_card)

        # 6. CN M2 / M1 Money Supply
        p_m2, prev_m2 = _latest_pair("CN_M2", "m2")
        if p_m2:
            m2_v = float(p_m2["m2"])
            m1_v = p_m2.get("m1")
            sc = p_m2.get("scissors")
            st = "资金活化走强" if (sc is not None and float(sc) >= 0) else ("剪刀差收敛" if (sc is not None and float(sc) >= -3.0) else "资金偏定期化")
            detail = f"M1 {float(m1_v):.1f}% · M1−M2 {float(sc):+.1f}% · {p_m2['month']}" if (m1_v is not None and sc is not None) else str(p_m2["month"])
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "CN_M2", "badge": "CN M2", "title": "中国 M2 / M1 货币增速", "value": f"{m2_v:.1f}%", "status": st, "detail": detail},
                    m2_v,
                    prev_m2,
                    "m2",
                )
            )

        # 7. CN PMI (Mfg + Non-Mfg)
        p_cnpmi, prev_cnpmi = _latest_pair("CN_PMI", "mfg")
        if p_cnpmi:
            mfg = float(p_cnpmi["mfg"])
            svc = p_cnpmi.get("svc")
            st = "扩张区间 (>50)" if mfg >= 50.0 else "收缩区间 (<50)"
            detail = f"非制造业 {float(svc):.1f} · {p_cnpmi['month']} · 荣枯线 50" if svc is not None else f"{p_cnpmi['month']} · 荣枯线 50"
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "CN_PMI", "badge": "CN PMI", "title": "中国制造业 PMI", "value": f"{mfg:.1f}", "status": st, "detail": detail},
                    mfg,
                    prev_cnpmi,
                    "mfg",
                    unit="",
                )
            )

        # 8. US ISM PMI (Mfg + Services)
        p_uspmi, prev_uspmi = _latest_pair("US_PMI", "mfg")
        if p_uspmi:
            mfg = float(p_uspmi["mfg"])
            svc = p_uspmi.get("svc")
            st = "强劲扩张 (>52)" if mfg >= 52.0 else ("温和扩张 (≥50)" if mfg >= 50.0 else "收缩区间 (<50)")
            detail = f"服务业 {float(svc):.1f} · {p_uspmi['month']} · 荣枯线 50" if svc is not None else f"{p_uspmi['month']} · 荣枯线 50"
            macro_economy.append(
                _attach_pct_delta(
                    {"id": "US_PMI", "badge": "US PMI", "title": "美国 ISM 制造业 PMI", "value": f"{mfg:.1f}", "status": st, "detail": detail},
                    mfg,
                    prev_uspmi,
                    "mfg",
                    unit="",
                )
            )

        return macro_economy

    async def get_quotes_snapshot(
        self,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fast path: fetch ONLY live quotes + derived macro ratios (never waits for 34-asset daily history or slow macro feeds)."""
        now = time.monotonic()
        was_stale = bool(
            not force_refresh
            and self._quote_cache
            and self._quote_cache[1]
            and (now - self._quote_cache[0]) >= self._quote_ttl
        )
        live_err: Exception | None = None
        try:
            live_map = await self._fetch_live_quotes(
                force_refresh=force_refresh,
                allow_stale=not force_refresh,
            )
        except Exception as exc:
            live_err = exc
            live_map = {}

        # Reuse already-cached daily history (0ms, zero network) if present for sparklines & fallback close
        cached_daily = self._daily_cache[1] if self._daily_cache else {}
        warning: str | None = None
        if live_err is not None:
            if not any(bool(rows) for rows in cached_daily.values()):
                raise live_err
            warning = f"实时行情源暂时受限，当前已降级展示最近收盘数据（{live_err}）"
        elif self._last_quote_source == "stale_cache":
            warning = "实时行情源暂时受限，当前展示最近一次成功缓存的快照"

        items = self._build_live_items(live_map, cached_daily)
        has_sparklines = any(len(it["sparkline"]) >= 2 for it in items)
        return {
            "as_of": None,
            "is_historical": False,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "quote_source": self._last_quote_source,
            "warning": warning,
            "stale": was_stale,
            "has_sparklines": has_sparklines,
            "groups": list(GLOBAL_MARKET_GROUPS),
            "items": items,
            "macro_ratios": self._compute_macro_ratios(items, daily_map=cached_daily),
        }

    async def get_timeline_snapshot(
        self,
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Return timeline dates + 30-day sparklines (live mode) or historical `as_of` snapshot items & ratios."""
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None
        now = time.monotonic()
        was_stale = bool(
            not force_refresh
            and self._daily_cache
            and any(bool(v) for v in self._daily_cache[1].values())
            and (now - self._daily_cache[0]) >= self._daily_ttl
        )
        daily_map = await self._ensure_daily_history(
            force_refresh=force_refresh,
            allow_stale=not force_refresh,
        )
        available_dates = self._collect_available_dates(daily_map)

        if target_date:
            items = self._build_historical_items(daily_map, target_date)
            return {
                "as_of": target_date,
                "is_historical": True,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "stale": was_stale,
                "groups": list(GLOBAL_MARKET_GROUPS),
                "available_dates": available_dates,
                "items": items,
                "macro_ratios": self._compute_macro_ratios(items, daily_map=daily_map, target_date=target_date),
                "sparklines": {it["id"]: it["sparkline"] for it in items},
                "latest_dates": {it["id"]: it["actual_date"] for it in items},
            }

        sparklines: dict[str, list[float]] = {}
        latest_dates: dict[str, str | None] = {}
        fallback_quotes: dict[str, dict[str, Any]] = {}
        for spec in GLOBAL_MARKET_ASSETS:
            hist = daily_map.get(spec.id) or []
            sparklines[spec.id] = [p["close"] for p in hist[-30:]]
            last_hist = hist[-1] if hist else None
            latest_dates[spec.id] = last_hist["date"] if last_hist else None
            if last_hist is not None:
                fallback_quotes[spec.id] = {
                    "price": last_hist["close"],
                    "change": last_hist["change"],
                    "change_pct": last_hist["change_pct"],
                    "high": last_hist["high"],
                    "low": last_hist["low"],
                    "open": last_hist["open"],
                    "prev_close": last_hist["prev_close"],
                    "actual_date": last_hist["date"],
                }

        cached_live = self._quote_cache[1] if self._quote_cache else {}
        live_items_for_ratios = self._build_live_items(cached_live, daily_map)
        return {
            "as_of": None,
            "is_historical": False,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "stale": was_stale,
            "groups": list(GLOBAL_MARKET_GROUPS),
            "available_dates": available_dates,
            "sparklines": sparklines,
            "latest_dates": latest_dates,
            "fallback_quotes": fallback_quotes,
            "macro_ratios": self._compute_macro_ratios(live_items_for_ratios, daily_map=daily_map),
        }

    async def get_macro_snapshot(
        self,
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
        market_temperatures: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return market temperatures + CNN/Crypto Fear & Greed + 8 CN/US macro economy cards independently."""
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None
        now = time.monotonic()
        sent_stale = bool(
            not force_refresh
            and self._sentiment_cache
            and (now - self._sentiment_cache[0]) >= self._sentiment_ttl
        )
        macro_stale = bool(
            not force_refresh
            and self._macro_econ_cache
            and (now - self._macro_econ_cache[0]) >= self._macro_econ_cache[1]
        )

        if target_date:
            (_, sent_hist), macro_bundle = await asyncio.gather(
                self._fetch_sentiment_bundle(force_refresh=False, allow_stale=True),
                self._fetch_macro_economy_bundle(force_refresh=False, allow_stale=True),
            )
            sentiment_gauges = self._build_historical_sentiment_gauges(sent_hist, target_date)
        else:
            force_refresh_macro = force_refresh and not self._is_macro_econ_cache_complete()
            (sentiment_gauges, _), macro_bundle = await asyncio.gather(
                self._fetch_sentiment_bundle(force_refresh=force_refresh, allow_stale=not force_refresh),
                self._fetch_macro_economy_bundle(
                    force_refresh=force_refresh_macro,
                    allow_stale=not force_refresh_macro,
                ),
            )

        return {
            "as_of": target_date,
            "is_historical": target_date is not None,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "stale": sent_stale or macro_stale,
            "market_temperatures": market_temperatures or {},
            "sentiment_gauges": sentiment_gauges,
            "macro_economy": self._build_macro_economy_cards(macro_bundle, target_date),
        }

    async def get_snapshot(
        self,
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
        market_temperatures: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return grouped global market snapshot (latest live or historical `as_of` date)."""
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None

        snapshot_warning: str | None = None
        if target_date:
            daily_map, (_, sent_hist), macro_bundle = await asyncio.gather(
                self._ensure_daily_history(force_refresh=force_refresh, allow_stale=not force_refresh),
                self._fetch_sentiment_bundle(force_refresh=False, allow_stale=True),
                self._fetch_macro_economy_bundle(force_refresh=False, allow_stale=True),
            )
            live_map: dict[str, dict[str, Any]] = {}
            sentiment_gauges = self._build_historical_sentiment_gauges(sent_hist, target_date)
        else:
            # Run all 4 concurrently while isolating live-quote failures so partial/daily/macro data can degrade gracefully.
            live_err: Exception | None = None

            async def _safe_live() -> dict[str, dict[str, Any]]:
                nonlocal live_err
                try:
                    return await self._fetch_live_quotes(
                        force_refresh=force_refresh,
                        allow_stale=not force_refresh,
                    )
                except Exception as exc:
                    live_err = exc
                    return {}

            force_refresh_macro = force_refresh and not self._is_macro_econ_cache_complete()
            live_map, daily_map, (sentiment_gauges, _), macro_bundle = await asyncio.gather(
                _safe_live(),
                self._ensure_daily_history(force_refresh=False, allow_stale=True),
                self._fetch_sentiment_bundle(force_refresh=force_refresh, allow_stale=not force_refresh),
                self._fetch_macro_economy_bundle(
                    force_refresh=force_refresh_macro,
                    allow_stale=not force_refresh_macro,
                ),
            )
            if live_err is not None:
                has_fallback_data = (
                    any(bool(rows) for rows in daily_map.values())
                    or bool(sentiment_gauges)
                    or any(bool(rows) for rows in macro_bundle.values())
                    or bool(market_temperatures)
                )
                if not has_fallback_data:
                    raise live_err
                snapshot_warning = f"实时行情源暂时受限，当前已降级展示最近收盘/宏观数据（{live_err}）"
            elif self._last_quote_source == "stale_cache":
                snapshot_warning = "实时行情源暂时受限，当前展示最近一次成功缓存的快照"

        available_dates = self._collect_available_dates(daily_map)
        items = (
            self._build_historical_items(daily_map, target_date)
            if target_date
            else self._build_live_items(live_map, daily_map)
        )
        macro_ratios = self._compute_macro_ratios(items, daily_map=daily_map, target_date=target_date)
        macro_economy = self._build_macro_economy_cards(macro_bundle, target_date)

        return {
            "as_of": target_date,
            "is_historical": target_date is not None,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "quote_source": "history" if target_date else self._last_quote_source,
            "warning": snapshot_warning,
            "groups": list(GLOBAL_MARKET_GROUPS),
            "items": items,
            "available_dates": available_dates,
            "market_temperatures": market_temperatures or {},
            "sentiment_gauges": sentiment_gauges,
            "macro_ratios": macro_ratios,
            "macro_economy": macro_economy,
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
            client = self._get_http_client()
            primary_exc: Exception | None = None
            if time.monotonic() >= self._eastmoney_kline_blocked_until:
                try:
                    raw_rows = await self._fetch_raw_kline(client, spec, klt=klt, limit=default_limit)
                    bars = _parse_eastmoney_kline_rows(raw_rows, spec, period_enum)
                except Exception as exc:
                    primary_exc = exc
                    if _is_eastmoney_block_error(exc):
                        self._eastmoney_kline_blocked_until = time.monotonic() + self._cooldown_seconds

            if not bars:
                fb_bars = await self._fetch_fallback_kline_bars(
                    client,
                    spec,
                    period_key=p_key,
                    period_enum=period_enum,
                    limit=default_limit,
                )
                if fb_bars:
                    bars = fb_bars
                elif cache_key in self._kline_cache and self._kline_cache[cache_key][1]:
                    bars = self._kline_cache[cache_key][1]
                elif primary_exc is not None:
                    raise primary_exc
                else:
                    bars = []

            if bars:
                self._kline_cache[cache_key] = (time.monotonic(), bars)

        filtered = list(bars)
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None
        if target_date:
            cutoff_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=SHANGHAI_TZ
            ).astimezone(timezone.utc)
            filtered = [b for b in filtered if b.timestamp <= cutoff_dt]

        if intraday_only and filtered and p_key in ("1m", "5m"):
            # Slice cleanly by exchange trading date (rolls US 21:00–23:59 ET overnight into next trade date)
            if spec.group == "us":
                latest_td = resolve_trading_date(filtered[-1].timestamp, Market.US)
                same_day = [b for b in filtered if resolve_trading_date(b.timestamp, Market.US) == latest_td]
            elif spec.group in ("commodities", "fx_macro"):
                cutoff_24h = filtered[-1].timestamp - timedelta(hours=24)
                same_day = [b for b in filtered if b.timestamp >= cutoff_24h]
            else:
                session_tz = _asset_exchange_tz(spec)
                latest_day = filtered[-1].timestamp.astimezone(session_tz).date()
                same_day = [b for b in filtered if b.timestamp.astimezone(session_tz).date() == latest_day]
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

    async def get_macro_indicator_history(
        self,
        indicator_id: str,
        *,
        as_of: str | None = None,
        days: int = 1095,
        force_refresh: bool = False,
        news_service: Any | None = None,
    ) -> dict[str, Any]:
        """Return up to 3-year historical daily time series for any of the 7 macro/sentiment dashboard cards."""
        key = indicator_id.upper().strip()
        target_date = as_of.strip()[:10] if as_of and as_of.strip() else None

        def _summarize(values: list[float]) -> dict[str, Any]:
            if not values:
                return {"latest": None, "min": None, "max": None, "avg": None, "count": 0}
            return {
                "latest": round(values[-1], 2),
                "min": round(min(values), 2),
                "max": round(max(values), 2),
                "avg": round(sum(values) / len(values), 2),
                "count": len(values),
            }

        if key in ("TEMP_HK", "TEMP_US", "TEMP_CN"):
            mkt_code = key.split("_", 1)[1]
            mkt_enum = Market(mkt_code)
            title_map = {"HK": "港股市场温度", "US": "美股市场温度", "CN": "A 股市场温度"}
            if news_service is None:
                raise ValueError("未配置 Longbridge 市场温度服务")
            raw_pts = await news_service.get_market_temperature_history(
                mkt_enum, days=days, force_refresh=force_refresh
            )
            points = [p for p in raw_pts if not target_date or p["date"] <= target_date]
            return {
                "id": key,
                "badge": mkt_code,
                "title": f"{title_map[mkt_code]} · 历史走势",
                "unit": "",
                "y_min": 0,
                "y_max": 100,
                "as_of": target_date,
                "series": [
                    {"key": "temperature", "name": "综合温度", "color": "#38bdf8", "style": "solid", "area": True},
                    {"key": "valuation", "name": "估值分位", "color": "#f59e0b", "style": "dashed", "area": False},
                    {"key": "sentiment", "name": "市场情绪", "color": "#a78bfa", "style": "dashed", "area": False},
                ],
                "thresholds": [
                    {"value": 75, "label": "偏热 75", "color": "#f43f5e"},
                    {"value": 50, "label": "中性 50", "color": "#64748b"},
                    {"value": 35, "label": "偏冷 35", "color": "#10b981"},
                ],
                "points": points,
                "summary": _summarize([float(p["temperature"]) for p in points]),
            }

        if key in ("CNN_FNG", "CRYPTO_FNG"):
            _, sent_hist = await self._fetch_sentiment_bundle(force_refresh=force_refresh)
            raw_pts = sent_hist.get(key) or []
            points = [p for p in raw_pts if not target_date or p["date"] <= target_date]
            is_cnn = key == "CNN_FNG"
            return {
                "id": key,
                "badge": "US" if is_cnn else "BTC",
                "title": "CNN 美股恐慌与贪婪 · 历史走势" if is_cnn else "加密市场恐慌与贪婪 · 历史走势",
                "unit": "",
                "y_min": 0,
                "y_max": 100,
                "as_of": target_date,
                "series": [
                    {
                        "key": "score",
                        "name": "恐慌与贪婪指数",
                        "color": "#a78bfa" if is_cnn else "#f59e0b",
                        "style": "solid",
                        "area": True,
                    }
                ],
                "thresholds": [
                    {"value": 75, "label": "极度贪婪 75", "color": "#f43f5e"},
                    {"value": 50, "label": "中性 50", "color": "#64748b"},
                    {"value": 25, "label": "极度恐慌 25", "color": "#10b981"},
                ],
                "points": points,
                "summary": _summarize([float(p["score"]) for p in points]),
            }

        if key == "GOLD_SILVER_RATIO":
            daily_map = await self._ensure_daily_history(force_refresh=force_refresh)
            xau_map = {r["date"]: r["close"] for r in (daily_map.get("XAU") or []) if r.get("close")}
            xag_map = {r["date"]: r["close"] for r in (daily_map.get("XAG") or []) if r.get("close")}
            common_dates = sorted(d for d in xau_map.keys() & xag_map.keys() if not target_date or d <= target_date)
            points = []
            for d in common_dates:
                g = xau_map[d]
                s = xag_map[d]
                if s > 0:
                    ratio = round(g / s, 2)
                    points.append(
                        {
                            "date": d,
                            "ratio": ratio,
                            "gold": round(g, 2),
                            "silver": round(s, 3),
                            "note": f"金 {g:.0f} / 银 {s:.2f}",
                        }
                    )
            return {
                "id": key,
                "badge": "AU/AG",
                "title": "金银比 (伦敦金 ÷ 伦敦银) · 历史走势",
                "unit": "",
                "y_min": None,
                "y_max": None,
                "as_of": target_date,
                "series": [
                    {"key": "ratio", "name": "金银比 (XAU/XAG)", "color": "#eab308", "style": "solid", "area": True}
                ],
                "thresholds": [
                    {"value": 80, "label": "历史偏高 80", "color": "#f59e0b"},
                    {"value": 65, "label": "历史偏低 65", "color": "#10b981"},
                ],
                "points": points,
                "summary": _summarize([float(p["ratio"]) for p in points]),
            }

        if key == "US_CN_SPREAD":
            daily_map = await self._ensure_daily_history(force_refresh=force_refresh)
            us_map = {r["date"]: r["close"] for r in (daily_map.get("US10Y") or []) if r.get("close") is not None}
            cn_map = {r["date"]: r["close"] for r in (daily_map.get("CN10Y") or []) if r.get("close") is not None}
            all_dates = sorted(d for d in (us_map.keys() | cn_map.keys()) if not target_date or d <= target_date)
            points = []
            last_us: float | None = None
            last_cn: float | None = None
            for d in all_dates:
                if d in us_map:
                    last_us = us_map[d]
                if d in cn_map:
                    last_cn = cn_map[d]
                if last_us is not None and last_cn is not None:
                    spread = round(last_us - last_cn, 3)
                    points.append(
                        {
                            "date": d,
                            "spread": spread,
                            "us10y": round(last_us, 3),
                            "cn10y": round(last_cn, 3),
                            "note": f"美债 {last_us:.2f}% − 中债 {last_cn:.2f}%",
                        }
                    )
            return {
                "id": key,
                "badge": "10Y",
                "title": "中美 10 年期国债利差 · 历史走势",
                "unit": "%",
                "y_min": None,
                "y_max": None,
                "as_of": target_date,
                "series": [
                    {"key": "spread", "name": "中美利差 (US10Y−CN10Y)", "color": "#38bdf8", "style": "solid", "area": True},
                    {"key": "us10y", "name": "美债 10Y", "color": "#f43f5e", "style": "dashed", "area": False},
                    {"key": "cn10y", "name": "中债 10Y", "color": "#10b981", "style": "dashed", "area": False},
                ],
                "thresholds": [
                    {"value": 0, "label": "零轴 0%", "color": "#64748b"},
                ],
                "points": points,
                "summary": _summarize([float(p["spread"]) for p in points]),
            }

        if key in ("US_CPI", "US_PPI", "CN_CPI", "CN_PPI", "US_FED_RATE", "CN_M2", "CN_PMI", "US_PMI"):
            bundle = await self._fetch_macro_economy_bundle(force_refresh=force_refresh)
            raw_pts = bundle.get(key) or []
            points = [p for p in raw_pts if not target_date or p["date"] <= target_date]

            if key == "US_CPI":
                return {
                    "id": key,
                    "badge": "US CPI",
                    "title": "美国 CPI 同比 (美元通胀) · 月度历史走势",
                    "unit": "%",
                    "y_min": 0,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "cpi", "name": "美国 CPI 同比 (名义)", "color": "#f43f5e", "style": "solid", "area": True},
                        {"key": "core_cpi", "name": "核心 CPI 同比 (剔除食品能源)", "color": "#f59e0b", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 3.0, "label": "偏高警戒 3.0%", "color": "#f43f5e"},
                        {"value": 2.0, "label": "美联储目标 2.0%", "color": "#10b981"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["cpi"]) for p in points if p.get("cpi") is not None]),
                }

            if key == "US_PPI":
                return {
                    "id": key,
                    "badge": "US PPI",
                    "title": "美国核心 PPI 同比与核心 PPI−CPI 剪刀差 · 月度历史走势",
                    "unit": "%",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "ppi_yoy", "name": "美国核心 PPI 同比", "color": "#fb923c", "style": "solid", "area": True},
                        {"key": "scissors", "name": "核心 PPI − 核心 CPI 剪刀差", "color": "#a78bfa", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 2.0, "label": "温和参考 2.0%", "color": "#f59e0b"},
                        {"value": 0.0, "label": "荣枯零轴 0%", "color": "#64748b"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["ppi_yoy"]) for p in points if p.get("ppi_yoy") is not None]),
                }

            if key == "CN_CPI":
                return {
                    "id": key,
                    "badge": "CN CPI",
                    "title": "中国 CPI 同比 · 月度历史走势",
                    "unit": "%",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "cpi", "name": "中国 CPI 同比", "color": "#38bdf8", "style": "solid", "area": True},
                    ],
                    "thresholds": [
                        {"value": 3.0, "label": "偏热警戒 3.0%", "color": "#f43f5e"},
                        {"value": 0.0, "label": "通缩分界 0%", "color": "#10b981"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["cpi"]) for p in points if p.get("cpi") is not None]),
                }

            if key == "CN_PPI":
                return {
                    "id": key,
                    "badge": "CN PPI",
                    "title": "中国 PPI 同比与 PPI−CPI 剪刀差 · 月度历史走势",
                    "unit": "%",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "ppi", "name": "中国 PPI 同比", "color": "#f59e0b", "style": "solid", "area": True},
                        {"key": "scissors", "name": "PPI − CPI 剪刀差", "color": "#a78bfa", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 0.0, "label": "荣枯零轴 0%", "color": "#64748b"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["ppi"]) for p in points if p.get("ppi") is not None]),
                }

            if key == "US_FED_RATE":
                return {
                    "id": key,
                    "badge": "FED",
                    "title": "美联储联邦基金目标利率 · 历史周期",
                    "unit": "%",
                    "y_min": 0,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "upper", "name": "目标利率上限", "color": "#f43f5e", "style": "solid", "area": True},
                        {"key": "lower", "name": "目标利率下限", "color": "#38bdf8", "style": "dashed", "area": False},
                    ],
                    "thresholds": [],
                    "points": points,
                    "summary": _summarize([float(p["upper"]) for p in points if p.get("upper") is not None]),
                }

            if key == "CN_M2":
                return {
                    "id": key,
                    "badge": "CN M2",
                    "title": "中国 M2 / M1 货币增速与剪刀差 · 月度历史走势",
                    "unit": "%",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "m2", "name": "M2 同比增速", "color": "#38bdf8", "style": "solid", "area": True},
                        {"key": "m1", "name": "M1 同比增速", "color": "#10b981", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 0.0, "label": "零轴 0%", "color": "#64748b"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["m2"]) for p in points if p.get("m2") is not None]),
                }

            if key == "CN_PMI":
                return {
                    "id": key,
                    "badge": "CN PMI",
                    "title": "中国 PMI (制造业 / 非制造业) · 月度历史走势",
                    "unit": "",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "mfg", "name": "制造业 PMI", "color": "#38bdf8", "style": "solid", "area": True},
                        {"key": "svc", "name": "非制造业 PMI", "color": "#a78bfa", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 50.0, "label": "荣枯线 50.0", "color": "#f59e0b"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["mfg"]) for p in points if p.get("mfg") is not None]),
                }

            if key == "US_PMI":
                return {
                    "id": key,
                    "badge": "US PMI",
                    "title": "美国 ISM PMI (制造业 / 服务业) · 月度历史走势",
                    "unit": "",
                    "y_min": None,
                    "y_max": None,
                    "as_of": target_date,
                    "series": [
                        {"key": "mfg", "name": "ISM 制造业 PMI", "color": "#10b981", "style": "solid", "area": True},
                        {"key": "svc", "name": "ISM 服务业 PMI", "color": "#f59e0b", "style": "dashed", "area": False},
                    ],
                    "thresholds": [
                        {"value": 50.0, "label": "荣枯线 50.0", "color": "#f43f5e"},
                    ],
                    "points": points,
                    "summary": _summarize([float(p["mfg"]) for p in points if p.get("mfg") is not None]),
                }

        raise ValueError(f"不支持的宏观情绪指标: {indicator_id}")
