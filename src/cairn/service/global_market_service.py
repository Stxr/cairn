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
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from cairn.core.models import Bar, Market, Period
from cairn.data.ops_log import OpsLogDatabase
from cairn.strategy.indicators import compute_common_indicators

EASTMONEY_QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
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
        self._sentiment_cache: tuple[float, list[dict[str, Any]], dict[str, list[dict[str, Any]]]] | None = None
        self._macro_econ_cache: tuple[float, dict[str, list[dict[str, Any]]]] | None = None
        self._macro_econ_lock = asyncio.Lock()
        self._kline_cache: dict[tuple[str, str], tuple[float, list[Bar]]] = {}
        self._daily_lock = asyncio.Lock()

    async def _fetch_macro_economy_bundle(
        self, force_refresh: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch 3+ years of 8 core CN & US macro economy monthly series (15-min TTL, zero LB quota)."""
        now = time.monotonic()
        if not force_refresh and self._macro_econ_cache and (now - self._macro_econ_cache[0]) < 900.0:
            return self._macro_econ_cache[1]

        async with self._macro_econ_lock:
            now = time.monotonic()
            if not force_refresh and self._macro_econ_cache and (now - self._macro_econ_cache[0]) < 900.0:
                return self._macro_econ_cache[1]

            client = self._external_client
            own_client = client is None
            if client is None:
                client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=10.0)

            async def _fetch_us_series(indicator_id: str) -> dict[str, float]:
                try:
                    resp = await client.get(
                        EASTMONEY_US_MACRO_URL,
                        params={
                            "reportName": "RPT_ECONOMICVALUE_USA",
                            "columns": "REPORT_DATE,INDICATOR_ID,VALUE",
                            "filter": f'(INDICATOR_ID="{indicator_id}")',
                            "pageNumber": 1,
                            "pageSize": 48,
                            "sortColumns": "REPORT_DATE",
                            "sortTypes": -1,
                        },
                    )
                    resp.raise_for_status()
                    rows = ((resp.json() or {}).get("result") or {}).get("data") or []
                    out: dict[str, float] = {}
                    for row in rows:
                        val = _safe_float(row.get("VALUE"))
                        d = str(row.get("REPORT_DATE") or "").strip()[:10]
                        if val is not None and len(d) == 10:
                            out[d] = round(val, 2)
                    return out
                except Exception as exc:
                    if self._ops_log is not None:
                        self._ops_log.safe_record_api_error(
                            source="eastmoney_macro",
                            endpoint=EASTMONEY_US_MACRO_URL,
                            method="GET",
                            status_code=getattr(getattr(exc, "response", None), "status_code", None),
                            error_type=type(exc).__name__,
                            message=f"{indicator_id}: {exc}",
                        )
                    return {}

            async def _fetch_cn_table(report_name: str, columns: str) -> list[dict[str, Any]]:
                try:
                    resp = await client.get(
                        EASTMONEY_US_MACRO_URL,
                        params={
                            "reportName": report_name,
                            "columns": columns,
                            "pageNumber": 1,
                            "pageSize": 48,
                            "sortColumns": "REPORT_DATE",
                            "sortTypes": -1,
                        },
                    )
                    resp.raise_for_status()
                    return ((resp.json() or {}).get("result") or {}).get("data") or []
                except Exception as exc:
                    if self._ops_log is not None:
                        self._ops_log.safe_record_api_error(
                            source="eastmoney_macro",
                            endpoint=EASTMONEY_US_MACRO_URL,
                            method="GET",
                            status_code=getattr(getattr(exc, "response", None), "status_code", None),
                            error_type=type(exc).__name__,
                            message=f"{report_name}: {exc}",
                        )
                    return []

            try:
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
            finally:
                if own_client:
                    await client.aclose()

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

            self._macro_econ_cache = (time.monotonic(), bundle)
            return bundle

    async def _fetch_sentiment_bundle(
        self, force_refresh: bool = False
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """Best-effort fetch of CNN US Fear & Greed and Crypto Fear & Greed (live + 1-year daily history)."""
        now = time.monotonic()
        if not force_refresh and self._sentiment_cache and (now - self._sentiment_cache[0]) < 300.0:
            return self._sentiment_cache[1], self._sentiment_cache[2]

        client = self._external_client
        own_client = client is None
        if client is None:
            client = httpx.AsyncClient(headers={"User-Agent": DEFAULT_UA}, timeout=6.0)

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
                resp = await client.get(f"{CNN_FNG_URL}/{start_3y}", headers=cnn_headers)
                if resp.status_code != 200:
                    resp = await client.get(CNN_FNG_URL, headers=cnn_headers)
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
                rating = str(fg.get("rating") or "")
                sub_parts: list[str] = []
                if prev_close is not None:
                    sub_parts.append(f"昨收 {round(prev_close)}")
                if prev_week is not None:
                    sub_parts.append(f"1周前 {round(prev_week)}")
                return (
                    {
                        "id": "CNN_FNG",
                        "badge": "US",
                        "title": "CNN 美股恐慌与贪婪",
                        "score": round(score, 1),
                        "max_score": 100,
                        "status": _translate_fng_rating(rating),
                        "detail": " · ".join(sub_parts) if sub_parts else rating,
                    },
                    hist_points,
                )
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
                resp = await client.get(CRYPTO_FNG_URL)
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
                detail = f"昨日 {int(prev_val)} · 7×24h 风险偏好" if prev_val is not None else "7×24h 全球风险偏好"
                return (
                    {
                        "id": "CRYPTO_FNG",
                        "badge": "BTC",
                        "title": "加密市场恐慌与贪婪",
                        "score": round(score, 1),
                        "max_score": 100,
                        "status": _translate_fng_rating(rating),
                        "detail": detail,
                    },
                    hist_points,
                )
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

        try:
            (cnn, cnn_hist), (crypto, crypto_hist) = await asyncio.gather(_get_cnn(), _get_crypto())
            if cnn:
                gauges.append(cnn)
            if cnn_hist:
                history_map["CNN_FNG"] = cnn_hist
            if crypto:
                gauges.append(crypto)
            if crypto_hist:
                history_map["CRYPTO_FNG"] = crypto_hist
        finally:
            if own_client:
                await client.aclose()

        self._sentiment_cache = (time.monotonic(), gauges, history_map)
        return gauges, history_map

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
                        raw_rows = await self._fetch_raw_kline(client, spec, klt=101, limit=800)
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
            daily_map, (_, sent_hist), macro_bundle = await asyncio.gather(
                self._ensure_daily_history(force_refresh=force_refresh),
                self._fetch_sentiment_bundle(force_refresh=False),
                self._fetch_macro_economy_bundle(force_refresh=False),
            )
            live_map: dict[str, dict[str, Any]] = {}
            sentiment_gauges: list[dict[str, Any]] = []
            for gid, badge, title in (
                ("CNN_FNG", "US", "CNN 美股恐慌与贪婪"),
                ("CRYPTO_FNG", "BTC", "加密市场恐慌与贪婪"),
            ):
                pts = [p for p in (sent_hist.get(gid) or []) if p["date"] <= target_date]
                if pts:
                    last_pt = pts[-1]
                    sentiment_gauges.append(
                        {
                            "id": gid,
                            "badge": badge,
                            "title": title,
                            "score": last_pt["score"],
                            "max_score": 100,
                            "status": last_pt["status"],
                            "detail": f"截至 {last_pt['date']} 历史读数",
                        }
                    )
        else:
            live_map, daily_map, (sentiment_gauges, _), macro_bundle = await asyncio.gather(
                self._fetch_live_quotes(force_refresh=force_refresh),
                self._ensure_daily_history(force_refresh=False),
                self._fetch_sentiment_bundle(force_refresh=force_refresh),
                self._fetch_macro_economy_bundle(force_refresh=force_refresh),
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

        # Build the 8 core CN & US Macro Economy cards (all replay historically with `as_of`!)
        def _latest_pt(key: str, required_field: str | None = None) -> dict[str, Any] | None:
            pts = macro_bundle.get(key) or []
            matched = [
                p
                for p in pts
                if (not target_date or p["date"] <= target_date)
                and (required_field is None or p.get(required_field) is not None)
            ]
            return matched[-1] if matched else None

        macro_economy: list[dict[str, Any]] = []

        # 1. US CPI YoY
        p_uscpi = _latest_pt("US_CPI", "cpi")
        if p_uscpi:
            v = float(p_uscpi["cpi"])
            core = p_uscpi.get("core_cpi")
            st = "通胀偏高 (>3%)" if v >= 3.0 else ("温和高于目标" if v > 2.2 else "接近 2% 目标")
            detail = f"核心 {float(core):.1f}% · {p_uscpi['month']} · 目标 2.0%" if core is not None else f"{p_uscpi['month']} · 目标 2.0%"
            macro_economy.append({"id": "US_CPI", "badge": "US CPI", "title": "美国 CPI 同比 (美元通胀)", "value": f"{v:.1f}%", "status": st, "detail": detail})

        # 2. US PPI (Core YoY + MoM + Core PPI - Core CPI scissors)
        p_usppi = _latest_pt("US_PPI", "ppi_yoy")
        if p_usppi:
            v = float(p_usppi["ppi_yoy"])
            mom = p_usppi.get("ppi_mom")
            sc = p_usppi.get("scissors")
            if sc is None:
                p_usppi_sc = _latest_pt("US_PPI", "scissors")
                if p_usppi_sc is not None:
                    sc = p_usppi_sc.get("scissors")
            st = "上游通胀高企" if v >= 3.0 else ("温和上行" if v > 0 else "生产端通缩")
            detail_parts: list[str] = []
            if sc is not None:
                detail_parts.append(f"PPI−CPI {float(sc):+.1f}%")
            if mom is not None:
                detail_parts.append(f"环比 {float(mom):+.1f}%")
            detail_parts.append(str(p_usppi["month"]))
            macro_economy.append({"id": "US_PPI", "badge": "US PPI", "title": "美国核心 PPI 同比", "value": f"{v:.1f}%", "status": st, "detail": " · ".join(detail_parts)})

        # 3. CN CPI YoY
        p_cncpi = _latest_pt("CN_CPI", "cpi")
        if p_cncpi:
            v = float(p_cncpi["cpi"])
            mom = p_cncpi.get("mom")
            st = "通胀偏热" if v >= 3.0 else ("温和通胀" if v >= 1.0 else ("低通胀区间" if v >= 0 else "通缩压力"))
            detail = f"环比 {float(mom):+.1f}% · {p_cncpi['month']}" if mom is not None else str(p_cncpi["month"])
            macro_economy.append({"id": "CN_CPI", "badge": "CN CPI", "title": "中国 CPI 同比", "value": f"{v:.1f}%", "status": st, "detail": detail})

        # 4. CN PPI YoY
        p_cnppi = _latest_pt("CN_PPI", "ppi")
        if p_cnppi:
            v = float(p_cnppi["ppi"])
            sc = p_cnppi.get("scissors")
            st = "上游涨价景气" if v >= 3.0 else ("温和扩张" if v > 0 else "工业品通缩")
            detail = f"PPI−CPI {float(sc):+.1f}% · {p_cnppi['month']}" if sc is not None else str(p_cnppi["month"])
            macro_economy.append({"id": "CN_PPI", "badge": "CN PPI", "title": "中国 PPI 同比", "value": f"{v:.1f}%", "status": st, "detail": detail})

        # 5. US Fed Funds Target Rate
        p_fed = _latest_pt("US_FED_RATE", "upper")
        if p_fed:
            up = float(p_fed["upper"])
            lo = float(p_fed["lower"])
            st = "高利率紧缩区" if up >= 4.5 else ("中性偏紧区" if up >= 3.0 else "宽松低利率区")
            macro_economy.append({"id": "US_FED_RATE", "badge": "FED", "title": "美联储联邦基金目标利率", "value": f"{lo:.2f}~{up:.2f}%", "status": st, "detail": f"上限 {up:.2f}% · {p_fed['month']}"})

        # 6. CN M2 / M1 Money Supply
        p_m2 = _latest_pt("CN_M2", "m2")
        if p_m2:
            m2_v = float(p_m2["m2"])
            m1_v = p_m2.get("m1")
            sc = p_m2.get("scissors")
            st = "资金活化走强" if (sc is not None and float(sc) >= 0) else ("剪刀差收敛" if (sc is not None and float(sc) >= -3.0) else "资金偏定期化")
            detail = f"M1 {float(m1_v):.1f}% · M1−M2 {float(sc):+.1f}% · {p_m2['month']}" if (m1_v is not None and sc is not None) else str(p_m2["month"])
            macro_economy.append({"id": "CN_M2", "badge": "CN M2", "title": "中国 M2 / M1 货币增速", "value": f"{m2_v:.1f}%", "status": st, "detail": detail})

        # 7. CN PMI (Mfg + Non-Mfg)
        p_cnpmi = _latest_pt("CN_PMI", "mfg")
        if p_cnpmi:
            mfg = float(p_cnpmi["mfg"])
            svc = p_cnpmi.get("svc")
            st = "扩张区间 (>50)" if mfg >= 50.0 else "收缩区间 (<50)"
            detail = f"非制造业 {float(svc):.1f} · {p_cnpmi['month']} · 荣枯线 50" if svc is not None else f"{p_cnpmi['month']} · 荣枯线 50"
            macro_economy.append({"id": "CN_PMI", "badge": "CN PMI", "title": "中国制造业 PMI", "value": f"{mfg:.1f}", "status": st, "detail": detail})

        # 8. US ISM PMI (Mfg + Services)
        p_uspmi = _latest_pt("US_PMI", "mfg")
        if p_uspmi:
            mfg = float(p_uspmi["mfg"])
            svc = p_uspmi.get("svc")
            st = "强劲扩张 (>52)" if mfg >= 52.0 else ("温和扩张 (≥50)" if mfg >= 50.0 else "收缩区间 (<50)")
            detail = f"服务业 {float(svc):.1f} · {p_uspmi['month']} · 荣枯线 50" if svc is not None else f"{p_uspmi['month']} · 荣枯线 50"
            macro_economy.append({"id": "US_PMI", "badge": "US PMI", "title": "美国 ISM 制造业 PMI", "value": f"{mfg:.1f}", "status": st, "detail": detail})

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
