"""Zero-dependency Tushare HTTP client and local Parquet Macro/Factor archive store.

Design principles (Occam's Razor):
- Calls Tushare Pro (or any Tushare-compatible HTTP gateway) directly via Cairn's
  existing `httpx` client — zero heavyweight `tushare`/`pandas`/`lxml` dependency.
- Built-in polite spacing (`min_interval_seconds >= 1.5s`) and automatic 65s backoff
  on rate limits (`code=429` / `40203` / HTTP 429) so community gateways stay healthy.
- Persists macro/ETF/factor tables atomically as Zstd Parquet under `data/macro/`,
  and converts OHLCV daily/minute bars into Cairn's standard `Bar` model so existing
  backtest, grid search, and AI analysis work seamlessly with zero schema forks.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from cairn.core.models import AdjustMode, Bar, CorpAction, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import SyncReport

DEFAULT_TUSHARE_URL = "https://api.tushare.pro"

# Top 4 CSI 300 ETFs representing the vast majority of CSI 300 ETF market cap
TOP_CSI300_ETFS: list[dict[str, str]] = [
    {"ts_code": "510300.SH", "name": "华泰柏瑞沪深300ETF", "short_name": "华泰柏瑞300"},
    {"ts_code": "510310.SH", "name": "易方达沪深300ETF", "short_name": "易方达300"},
    {"ts_code": "510330.SH", "name": "华夏沪深300ETF", "short_name": "华夏300"},
    {"ts_code": "159919.SZ", "name": "嘉实沪深300ETF", "short_name": "嘉实300"},
]

EXTRA_BROAD_INDICES: list[str] = [
    "000300.SH",  # 沪深300
    "000016.SH",  # 上证50
    "000905.SH",  # 中证500
    "000852.SH",  # 中证1000
    "399006.SZ",  # 创业板指
    "000688.SH",  # 科创50
]

EXTRA_FLAGSHIP_ETFS: list[str] = [
    "510050.SH",  # 上证50ETF
    "510500.SH",  # 中证500ETF
    "512100.SH",  # 中证1000ETF
    "159915.SZ",  # 创业板ETF
    "588000.SH",  # 科创50ETF
]

# 11 SPDR Select Sector ETFs (US GICS Level-1 Sectors)
US_SECTOR_ETFS: list[tuple[str, str]] = [
    ("XLK.US", "美国科技 (XLK)"),
    ("XLF.US", "美国金融 (XLF)"),
    ("XLV.US", "美国医疗 (XLV)"),
    ("XLE.US", "美国能源 (XLE)"),
    ("XLI.US", "美国工业 (XLI)"),
    ("XLY.US", "可选消费 (XLY)"),
    ("XLP.US", "必需消费 (XLP)"),
    ("XLU.US", "公用事业 (XLU)"),
    ("XLB.US", "基础材料 (XLB)"),
    ("XLRE.US", "房地产 (XLRE)"),
    ("XLC.US", "通信服务 (XLC)"),
]

# US Broad Equity, Bond, Credit, Gold, Commodity, Dollar & EM ETFs
US_CROSS_ASSET_ETFS: list[tuple[str, str]] = [
    ("SPY.US", "标普500 ETF"),
    ("QQQ.US", "纳指100 ETF"),
    ("DIA.US", "道琼斯 ETF"),
    ("IWM.US", "罗素2000 ETF"),
    ("SOXX.US", "半导体 ETF"),
    ("SHY.US", "1-3年短美债 ETF"),
    ("IEF.US", "7-10年中美债 ETF"),
    ("TLT.US", "20年+长美债 ETF"),
    ("HYG.US", "高收益信用债 ETF"),
    ("LQD.US", "投资级企业债 ETF"),
    ("GLD.US", "黄金 ETF"),
    ("USO.US", "原油 ETF"),
    ("UUP.US", "美元指数 ETF"),
    ("EEM.US", "新兴市场 ETF"),
]

# High-signal US 3-statement line items (each fetches 10+ years in 1 API call via ind_name filter)
US_STATEMENT_ITEMS: dict[str, list[tuple[str, str]]] = {
    "us_income": [
        ("rd_exp", "研发费用"),
        ("gross_profit_is", "毛利"),
        ("oper_profit", "营业利润"),
        ("diluted_shares", "摊薄加权平均股数-普通股"),
    ],
    "us_balancesheet": [
        ("total_assets", "总资产"),
        ("total_liab", "总负债"),
        ("total_equity", "归属于母公司股东权益"),
        ("cash_equiv", "现金及现金等价物"),
    ],
    "us_cashflow": [
        ("buyback", "回购股份"),
        ("sbc", "基于股票的补偿费"),
        ("ocf", "经营活动产生的现金流量净额"),
        ("icf", "投资活动产生的现金流量净额"),
    ],
}


class TushareError(RuntimeError):
    """Raised when a Tushare HTTP API call fails after retries."""


class TushareAuthError(TushareError):
    """Raised when the configured Tushare token is invalid or expired."""


_TUSHARE_AUTH_ERROR_HINTS: tuple[str, ...] = (
    "失效",
    "无效",
    "不对",
    "不正确",
    "过期",
    "invalid",
    "expired",
)


class TushareHttpClient:
    """Polite, rate-limited, retry-capable Tushare HTTP JSON client."""

    def __init__(
        self,
        *,
        token: str,
        http_url: str = DEFAULT_TUSHARE_URL,
        min_interval_seconds: float = 1.6,
        rate_limit_backoff_seconds: float = 65.0,
        max_retries: int = 5,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.token = token.strip()
        self.http_url = (http_url or DEFAULT_TUSHARE_URL).strip()
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self.rate_limit_backoff_seconds = max(1.0, rate_limit_backoff_seconds)
        self.max_retries = max(1, max_retries)
        self.timeout_seconds = timeout_seconds
        self._last_call_monotonic: float = 0.0
        self._auth_error: TushareAuthError | None = None
        self.total_requests: int = 0
        self.rate_limit_hits: int = 0

    def _redact(self, text: str) -> str:
        """Mask the configured token in any remote error payload before logging/persisting."""
        if not text or not self.token:
            return text
        return text.replace(self.token, "***")

    @staticmethod
    def _is_token_auth_error(code: Any, msg: str) -> bool:
        low = (msg or "").lower()
        if "token" not in low:
            return False
        if code in (-1, "-1", 40101, "40101"):
            return True
        return any(hint in low for hint in _TUSHARE_AUTH_ERROR_HINTS)

    def _sleep_for_spacing(self) -> None:
        if self.min_interval_seconds <= 0 or self._last_call_monotonic <= 0:
            return
        elapsed = time.monotonic() - self._last_call_monotonic
        if elapsed < self.min_interval_seconds:
            time.sleep(self.min_interval_seconds - elapsed)

    def query(
        self,
        api_name: str,
        params: dict[str, Any] | None = None,
        fields: str = "",
    ) -> list[dict[str, Any]]:
        """Execute a single Tushare HTTP JSON query with spacing & 429 retry."""
        if not self.token:
            raise TushareError("未配置 TUSHARE_TOKEN，无法调用 Tushare 接口。")
        if self._auth_error is not None:
            raise self._auth_error

        payload: dict[str, Any] = {
            "api_name": api_name,
            "token": self.token,
            "params": params or {},
        }
        if fields:
            payload["fields"] = fields

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self._sleep_for_spacing()
            self._last_call_monotonic = time.monotonic()
            self.total_requests += 1
            try:
                with httpx.Client(timeout=self.timeout_seconds) as client:
                    resp = client.post(self.http_url, json=payload)
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries:
                    wait = min(self.rate_limit_backoff_seconds, 5.0 * attempt)
                    time.sleep(wait)
                    continue
                raise TushareError(f"Tushare {api_name} 网络请求失败: {exc}") from exc

            if resp.status_code == 429 or resp.status_code >= 500:
                self.rate_limit_hits += 1
                last_err = TushareError(f"HTTP {resp.status_code}: {self._redact(resp.text[:200])}")
                if attempt < self.max_retries:
                    body_txt = resp.text[:200]
                    wait_s = (
                        min(self.rate_limit_backoff_seconds, 2.5 * attempt)
                        if ("线程" in body_txt or "并发" in body_txt)
                        else min(self.rate_limit_backoff_seconds, 15.0 * attempt)
                    )
                    time.sleep(wait_s)
                    continue
                raise last_err

            try:
                body = resp.json()
            except Exception as exc:
                raise TushareError(f"Tushare {api_name} 返回非 JSON: {self._redact(resp.text[:200])}") from exc

            code = body.get("code")
            msg = self._redact(str(body.get("msg") or ""))
            if code in (0, "0", None):
                data = body.get("data") or {}
                cols = data.get("fields") or []
                items = data.get("items") or []
                return [dict(zip(cols, row)) for row in items]

            if self._is_token_auth_error(code, msg):
                err = TushareAuthError(f"Tushare {api_name} 鉴权失败 (code={code}): {msg}")
                self._auth_error = err
                raise err

            is_concurrency_limited = (
                "线程" in msg
                or "并发" in msg
                or "concurrent" in msg.lower()
            )
            is_burst_limited = "过快" in msg
            is_rate_limited = (
                is_concurrency_limited
                or is_burst_limited
                or code in (429, "429", 40203, "40203")
                or "频率" in msg
                or "每分钟" in msg
                or "limit" in msg.lower()
            )
            if is_rate_limited and attempt < self.max_retries:
                self.rate_limit_hits += 1
                last_err = TushareError(f"Tushare {api_name} 限频 (code={code}): {msg}")
                if is_concurrency_limited:
                    wait_s = min(self.rate_limit_backoff_seconds, 2.5 * attempt)
                elif is_burst_limited:
                    wait_s = min(self.rate_limit_backoff_seconds, 15.0 * attempt)
                else:
                    wait_s = self.rate_limit_backoff_seconds
                time.sleep(wait_s)
                continue

            raise TushareError(f"Tushare {api_name} 错误 (code={code}): {msg}")

        raise last_err or TushareError(f"Tushare {api_name} 请求失败")

    def query_date_paginated(
        self,
        api_name: str,
        params: dict[str, Any],
        *,
        date_field: str = "trade_date",
        start_date: str,
        end_date: str,
        fields: str = "",
        page_size_hint: int = 1900,
    ) -> list[dict[str, Any]]:
        """Paginate backward by date when single calls hit row caps (e.g. 2000 rows)."""
        all_rows: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        cur_end = end_date

        for _ in range(25):
            if cur_end < start_date:
                break
            req_params = {**params, "start_date": start_date, "end_date": cur_end}
            rows = self.query(api_name, req_params, fields=fields)
            if not rows:
                break

            min_date_seen: str | None = None
            new_count = 0
            for r in rows:
                d_val = str(r.get(date_field) or "")
                dedup_key = f"{r.get('ts_code', '')}|{d_val}|{r.get('exchange_id', '')}"
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    all_rows.append(r)
                    new_count += 1
                if d_val and (min_date_seen is None or d_val < min_date_seen):
                    min_date_seen = d_val

            if len(rows) < page_size_hint or min_date_seen is None or min_date_seen <= start_date or new_count == 0:
                break

            try:
                prev_dt = datetime.strptime(min_date_seen[:8], "%Y%m%d") - timedelta(days=1)
                cur_end = prev_dt.strftime("%Y%m%d")
            except ValueError:
                break

        all_rows.sort(key=lambda r: str(r.get(date_field) or ""))
        return all_rows


# ---------------------------------------------------------------------------
# Symbol Classification & Conversion Helpers
# ---------------------------------------------------------------------------


def classify_cn_symbol(symbol: str) -> str:
    """Classify a Cairn CN symbol as `index` | `etf` | `stock`."""
    sym = symbol.upper().strip()
    code, _, suffix = sym.partition(".")
    if suffix == "SH" and code.startswith("000"):
        return "index"
    if suffix == "SZ" and code.startswith("399"):
        return "index"
    if suffix == "SH" and code.startswith(("51", "56", "58")):
        return "etf"
    if suffix == "SZ" and code.startswith(("15", "16")):
        return "etf"
    return "stock"


def cairn_to_tushare_code(symbol: str) -> tuple[str | None, Market]:
    """Map a Cairn symbol (`700.HK`, `AAPL.US`, `600519.SH`) to Tushare `ts_code`."""
    sym = symbol.upper().strip()
    market = Market.from_symbol(sym)
    code, _, suffix = sym.partition(".")
    if market == Market.CN:
        return sym, market
    if market == Market.HK:
        if not code.isdigit():
            return None, market  # Skip non-numeric HK indices like HSI.HK
        return f"{code.zfill(5)}.HK", market
    if market == Market.US:
        if code.startswith(".") or not code:
            return None, market  # Skip US index tickers like .SPX.US
        return code, market
    return None, market


def tushare_daily_to_bars(
    symbol: str,
    market: Market,
    rows: list[dict[str, Any]],
    *,
    is_cn_lot_vol: bool = True,
) -> list[Bar]:
    """Convert Tushare daily OHLCV dicts to Cairn `Bar` instances (raw NoAdjust, UTC, volume in shares)."""
    tz = MARKET_TIMEZONES[market]
    bars: list[Bar] = []
    for r in rows:
        td = str(r.get("trade_date") or "").strip()
        if len(td) != 8 or not td.isdigit():
            continue
        o = r.get("open")
        h = r.get("high")
        lo = r.get("low")
        c = r.get("close")
        if o is None or h is None or lo is None or c is None:
            continue
        try:
            open_p, high_p, low_p, close_p = float(o), float(h), float(lo), float(c)
        except (TypeError, ValueError):
            continue
        if close_p <= 0:
            continue

        dt_local = datetime(int(td[:4]), int(td[4:6]), int(td[6:8]), 0, 0, tzinfo=tz)
        ts_utc = dt_local.astimezone(timezone.utc)

        raw_vol_f = float(r.get("vol") or 0.0)
        raw_amt_f = float(r.get("amount") or 0.0)
        if market == Market.CN and is_cn_lot_vol:
            # Tushare CN daily / fund_daily / index_daily: vol is in lots (手=100股), amount is in 千元
            raw_vol = int(round(raw_vol_f))
            vol_shares = int(round(raw_vol_f * 100.0))
            turnover = round(raw_amt_f * 1000.0, 2)
        else:
            # Tushare hk_daily & us_daily: vol is in shares, amount is in native currency
            vol_shares = int(round(raw_vol_f))
            raw_vol = vol_shares
            turnover = round(raw_amt_f, 2)

        bars.append(
            Bar(
                symbol=symbol.upper(),
                market=market,
                period=Period.DAY,
                timestamp=ts_utc,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=max(0, vol_shares),
                raw_volume=max(0, raw_vol),
                turnover=max(0.0, turnover),
                session="normal",
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def tushare_mins_to_bars(
    symbol: str,
    rows: list[dict[str, Any]],
    period: Period = Period.MIN_1,
    *,
    align_left_endpoint: bool = True,
) -> list[Bar]:
    """Convert Tushare `stk_mins` CN rows to Cairn `Bar` objects (vol in shares, amount in RMB).

    When `align_left_endpoint=True` (default for 1m bars), Tushare's right-endpoint
    timestamps (`09:31..11:30`, `13:01..14:59`) are shifted by -1 minute to match
    Cairn / Longbridge's left-endpoint convention (`09:30..11:29`, `13:00..14:58`),
    and the `09:30` opening call auction is aggregated with the `09:30~09:31` bar.
    """
    tz = ZoneInfo("Asia/Shanghai")
    parsed_rows: list[tuple[datetime, float, float, float, float, int, float]] = []
    for r in rows:
        tt = str(r.get("trade_time") or "").strip()
        if len(tt) < 16:
            continue
        try:
            dt_naive = datetime.strptime(tt[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                dt_naive = datetime.strptime(tt[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                continue
        try:
            open_p = float(r["open"])
            high_p = float(r["high"])
            low_p = float(r["low"])
            close_p = float(r["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if close_p <= 0:
            continue
        vol_shares = max(0, int(round(float(r.get("vol") or 0.0))))
        turnover = max(0.0, float(r.get("amount") or 0.0))
        dt_local = dt_naive.replace(tzinfo=tz)
        parsed_rows.append((dt_local, open_p, high_p, low_p, close_p, vol_shares, turnover))

    # Process in chronological order so 09:30 auction + 09:31 continuous merge keeps open=first, close=last
    parsed_rows.sort(key=lambda item: item[0])

    # Group by aligned UTC timestamp
    buckets: dict[datetime, list[tuple[float, float, float, float, int, float]]] = {}
    for dt_local, open_p, high_p, low_p, close_p, vol_shares, turnover in parsed_rows:
        aligned_local = dt_local
        if align_left_endpoint and period == Period.MIN_1:
            hm = (dt_local.hour, dt_local.minute)
            # Keep 09:30 (opening auction) and 15:00 (closing auction); shift all continuous bars -1 min
            if hm not in ((9, 30), (15, 0)):
                aligned_local = dt_local - timedelta(minutes=1)
        ts_utc = aligned_local.astimezone(timezone.utc)
        buckets.setdefault(ts_utc, []).append((open_p, high_p, low_p, close_p, vol_shares, turnover))

    bars: list[Bar] = []
    sym_upper = symbol.upper()
    for ts_utc in sorted(buckets):
        items = buckets[ts_utc]
        agg_open = items[0][0]
        agg_high = max(x[1] for x in items)
        agg_low = min(x[2] for x in items)
        agg_close = items[-1][3]
        agg_vol = sum(x[4] for x in items)
        agg_amt = round(sum(x[5] for x in items), 2)
        bars.append(
            Bar(
                symbol=sym_upper,
                market=Market.CN,
                period=period,
                timestamp=ts_utc,
                open=agg_open,
                high=agg_high,
                low=agg_low,
                close=agg_close,
                volume=agg_vol,
                raw_volume=max(0, int(round(agg_vol / 100.0))),
                turnover=agg_amt,
                session="normal",
            )
        )
    return bars


def adj_factors_to_corp_actions(
    symbol: str,
    adj_rows: list[dict[str, Any]],
    daily_close_by_date: dict[str, float],
    *,
    source: str = "tushare_adj",
) -> list[CorpAction]:
    """Synthesize Cairn `CorpAction` events from Tushare `adj_factor` / `fund_adj` jumps for dynamic forward adjust."""
    ordered = sorted(
        [r for r in adj_rows if r.get("trade_date") and r.get("adj_factor") is not None],
        key=lambda r: str(r["trade_date"]),
    )
    if len(ordered) < 2:
        return []

    actions: list[CorpAction] = []
    prev_factor = float(ordered[0]["adj_factor"])
    prev_date = str(ordered[0]["trade_date"])

    for r in ordered[1:]:
        cur_date = str(r["trade_date"])
        cur_factor = float(r["adj_factor"])
        if prev_factor > 0 and cur_factor > 0:
            ratio = cur_factor / prev_factor
            if abs(ratio - 1.0) > 1e-4:
                ex_date_iso = f"{cur_date[:4]}-{cur_date[4:6]}-{cur_date[6:8]}"
                pre_close = daily_close_by_date.get(prev_date, 0.0)
                if 1.0 < ratio < 1.15 and pre_close > 0:
                    # Pure or predominantly cash dividend: keep volume unscaled via cash_dividend
                    cash_div = round(pre_close * (1.0 - 1.0 / ratio), 6)
                    actions.append(
                        CorpAction(
                            symbol=symbol.upper(),
                            ex_date=ex_date_iso,
                            cash_dividend=max(0.0, cash_div),
                            split_ratio=1.0,
                            source=source,
                        )
                    )
                elif ratio > 0:
                    actions.append(
                        CorpAction(
                            symbol=symbol.upper(),
                            ex_date=ex_date_iso,
                            cash_dividend=0.0,
                            split_ratio=round(ratio, 6),
                            source=source,
                        )
                    )
        prev_factor = cur_factor
        prev_date = cur_date

    return actions


def fund_nav_to_corp_actions(
    symbol: str,
    nav_rows: list[dict[str, Any]],
    daily_close_by_date: dict[str, float],
) -> list[CorpAction]:
    """Synthesize Cairn `CorpAction` events from Tushare `fund_nav` (`adj_nav / unit_nav`) jumps.

    Includes the unit-scale glitch guard (rejecting >3x factor jumps such as 100-yuan par -> 1-yuan par
    re-indexing when raw close price did not split inversely).
    """
    raw_pairs: list[tuple[str, float]] = []
    ordered = sorted(
        nav_rows,
        key=lambda r: str(r.get("nav_date") or r.get("end_date") or "")[:8],
    )
    for r in ordered:
        d8 = str(r.get("nav_date") or r.get("end_date") or "")[:8]
        u = r.get("unit_nav")
        a = r.get("adj_nav")
        if len(d8) == 8 and u is not None and a is not None and float(u) > 0 and float(a) > 0:
            raw_pairs.append((d8, float(a) / float(u)))

    if len(raw_pairs) < 2:
        return []

    # Filter unit-scale glitches chronologically
    clean_pairs: list[tuple[str, float]] = []
    prev_af: float | None = None
    prev_d8: str | None = None
    for d8, af in raw_pairs:
        if prev_af is not None and prev_af > 0:
            af_ratio = af / prev_af
            if af_ratio < 0.3 or af_ratio > 3.0:
                c_now = daily_close_by_date.get(d8)
                c_prev = daily_close_by_date.get(prev_d8 or "")
                px_ratio = (c_now / c_prev) if (c_now and c_prev and c_prev > 0) else 1.0
                if not (0.7 <= af_ratio * px_ratio <= 1.3):
                    continue
        clean_pairs.append((d8, af))
        prev_af = af
        prev_d8 = d8

    if len(clean_pairs) < 2:
        return []

    sym = symbol.upper().strip()
    actions: list[CorpAction] = []
    p_d8, p_af = clean_pairs[0]
    for d8, af in clean_pairs[1:]:
        if p_af > 0 and af > 0:
            ratio = af / p_af
            if abs(ratio - 1.0) > 1e-4:
                ex_date_iso = f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"
                pre_close = daily_close_by_date.get(p_d8, 0.0)
                if 1.0 < ratio < 1.15 and pre_close > 0:
                    cash_div = round(pre_close * (1.0 - 1.0 / ratio), 6)
                    actions.append(
                        CorpAction(
                            symbol=sym,
                            ex_date=ex_date_iso,
                            cash_dividend=max(0.0, cash_div),
                            split_ratio=1.0,
                            source="tushare_fund_nav",
                        )
                    )
                elif ratio > 0:
                    actions.append(
                        CorpAction(
                            symbol=sym,
                            ex_date=ex_date_iso,
                            cash_dividend=0.0,
                            split_ratio=round(ratio, 6),
                            source="tushare_fund_nav",
                        )
                    )
        p_d8, p_af = d8, af

    return actions


def _snap_split_ratio(raw_ratio: float) -> float:
    """Snap noisy price-ratio estimates to exact common corporate split ratios when within 1.5%."""
    if raw_ratio <= 0:
        return 1.0
    candidates = [float(n) for n in range(2, 51)] + [1.0 / n for n in range(2, 51)] + [1.2, 1.25, 1.5, 2.5, 3.5]
    for cand in candidates:
        if abs(raw_ratio - cand) / cand <= 0.015:
            return round(cand, 6)
    return round(raw_ratio, 6)


def unadjust_bars_with_splits(bars: list[Bar], splits: list[CorpAction]) -> list[Bar]:
    """Convert split-adjusted bars back to raw NoAdjust scale given known future split CorpActions."""
    valid_splits = sorted(
        [a for a in splits if a.split_ratio > 0 and abs(a.split_ratio - 1.0) > 1e-4],
        key=lambda a: a.ex_date,
    )
    if not bars or not valid_splits:
        return bars

    tz = MARKET_TIMEZONES[bars[0].market]
    out: list[Bar] = []
    for b in bars:
        d_iso = b.timestamp.astimezone(tz).strftime("%Y-%m-%d")
        mult = 1.0
        for sp in valid_splits:
            if d_iso < sp.ex_date:
                mult *= sp.split_ratio
        if abs(mult - 1.0) <= 1e-6:
            out.append(b)
        else:
            out.append(
                Bar(
                    symbol=b.symbol,
                    market=b.market,
                    period=b.period,
                    timestamp=b.timestamp,
                    open=round(b.open * mult, 6),
                    high=round(b.high * mult, 6),
                    low=round(b.low * mult, 6),
                    close=round(b.close * mult, 6),
                    volume=max(0, int(round(b.volume / mult))),
                    raw_volume=max(0, int(round(b.raw_volume / mult))),
                    turnover=b.turnover,
                    session=b.session,
                )
            )
    return out


def reconcile_split_and_splice_bars(
    symbol: str,
    market: Market,
    local_bars: list[Bar],
    ts_daily_rows: list[dict[str, Any]],
    ts_adj_rows: list[dict[str, Any]] | None = None,
) -> tuple[list[Bar], list[CorpAction], dict[str, Any]]:
    """Reconcile split-adjusted Tushare daily bars spliced against Longbridge NoAdjust bars.

    Detects:
    1. Splice boundaries where pre-splice Tushare split-adjusted bars (`local/ts ≈ 1.0`) meet
       post-splice Longbridge raw bars (`local/ts = S > 1.15` or `< 0.85`), scaling pre-splice
       bars by `S` so the entire `MarketDataStore` series is continuous `NoAdjust`.
    2. True corporate split ex-dates where raw Longbridge bars drop/jump by `split_ratio` while
       Tushare `us_daily`/`hk_daily` stays smooth, emitting exact `CorpAction(split_ratio=...)`.
    3. Optional cash dividends from `us_daily_adj / us_daily` ratio steps.
    """
    sym = symbol.upper().strip()
    if not local_bars or not ts_daily_rows:
        return list(local_bars), [], {"splice_fixes": [], "splits": [], "dividends": 0}

    tz = MARKET_TIMEZONES[market]
    ts_close: dict[str, float] = {}
    for r in ts_daily_rows:
        td = str(r.get("trade_date") or "").strip()[:8]
        c = r.get("close")
        if len(td) == 8 and c is not None and float(c) > 0:
            ts_close[f"{td[:4]}-{td[4:6]}-{td[6:8]}"] = float(c)

    ordered = sorted(local_bars, key=lambda b: b.timestamp)
    local_dates = [b.timestamp.astimezone(tz).strftime("%Y-%m-%d") for b in ordered]

    # Collect (index, date_iso, local_close, ts_close, ratio) for overlapping trade dates
    overlap: list[tuple[int, str, float, float, float]] = []
    for idx, (b, d_iso) in enumerate(zip(ordered, local_dates)):
        tc = ts_close.get(d_iso)
        if tc is not None and tc > 0 and b.close > 0:
            overlap.append((idx, d_iso, b.close, tc, b.close / tc))

    if len(overlap) < 2:
        return ordered, [], {"splice_fixes": [], "splits": [], "dividends": 0}

    splice_events: list[tuple[int, str, float]] = []  # (bar_idx, date_iso, scale_pre)
    split_actions: list[CorpAction] = []
    seen_split_dates: set[str] = set()

    for j in range(1, len(overlap)):
        prev_idx, _prev_d, prev_lc, prev_tc, r_prev = overlap[j - 1]
        cur_idx, cur_d, cur_lc, cur_tc, r_cur = overlap[j]
        if prev_lc <= 0 or prev_tc <= 0 or r_prev <= 0 or r_cur <= 0:
            continue

        ts_ret = cur_tc / prev_tc
        loc_ret = cur_lc / prev_lc
        rel_jump = loc_ret / ts_ret  # == r_cur / r_prev

        # Ignore days where Tushare itself had a partial-batch split jump while local was smooth
        if not (0.70 <= ts_ret <= 1.35):
            continue
        if 0.85 <= rel_jump <= 1.18:
            continue

        # Branch 1: Splice cliff (pre-bar matched split-adjusted Tushare ~1.0, post-bar jumped to raw NoAdjust)
        if abs(r_prev - 1.0) < 0.05 and abs(r_cur - 1.0) >= 0.15:
            scale_pre = _snap_split_ratio(r_cur / r_prev)
            splice_events.append((cur_idx, cur_d, scale_pre))
        else:
            # Branch 2: True corporate split on cur_d (raw local price split while Tushare stayed smooth)
            split_ratio = _snap_split_ratio(r_prev / r_cur)
            if abs(split_ratio - 1.0) > 0.05 and cur_d not in seen_split_dates:
                seen_split_dates.add(cur_d)
                split_actions.append(
                    CorpAction(
                        symbol=sym,
                        ex_date=cur_d,
                        cash_dividend=0.0,
                        split_ratio=split_ratio,
                        source="tushare_split_reconcile",
                    )
                )

    # Apply splice pre-bar scaling so cached bars are continuous NoAdjust
    repaired = list(ordered)
    if splice_events:
        bar_mults = [1.0] * len(repaired)
        for cur_idx, _cur_d, scale_pre in splice_events:
            for k in range(cur_idx):
                bar_mults[k] *= scale_pre
        new_bars: list[Bar] = []
        for b, m in zip(repaired, bar_mults):
            if abs(m - 1.0) <= 1e-6:
                new_bars.append(b)
            else:
                new_bars.append(
                    Bar(
                        symbol=b.symbol,
                        market=b.market,
                        period=b.period,
                        timestamp=b.timestamp,
                        open=round(b.open * m, 6),
                        high=round(b.high * m, 6),
                        low=round(b.low * m, 6),
                        close=round(b.close * m, 6),
                        volume=max(0, int(round(b.volume / m))),
                        raw_volume=max(0, int(round(b.raw_volume / m))),
                        turnover=b.turnover,
                        session=b.session,
                    )
                )
        repaired = new_bars

    # Optional: extract cash dividends from us_daily_adj / us_daily ratio jumps
    div_actions: list[CorpAction] = []
    if ts_adj_rows:
        repaired_close_by_d = {
            b.timestamp.astimezone(tz).strftime("%Y-%m-%d"): b.close for b in repaired
        }
        adj_close: dict[str, float] = {}
        for r in ts_adj_rows:
            td = str(r.get("trade_date") or "").strip()[:8]
            c = r.get("close")
            if len(td) == 8 and c is not None and float(c) > 0:
                adj_close[f"{td[:4]}-{td[4:6]}-{td[6:8]}"] = float(c)
        common_dates = sorted(set(ts_close.keys()) & set(adj_close.keys()))
        prev_af: float | None = None
        prev_d_iso: str | None = None
        for d_iso in common_dates:
            af = adj_close[d_iso] / ts_close[d_iso]
            if prev_af is not None and prev_af > 0 and prev_d_iso is not None:
                step = af / prev_af
                # Dividend ex-date increases forward-adj/raw ratio by >0.05% (and <25%)
                if 1.0005 < step < 1.25 and d_iso not in seen_split_dates:
                    pre_raw = repaired_close_by_d.get(prev_d_iso)
                    if pre_raw is not None and pre_raw > 0:
                        cash_div = round(pre_raw * (1.0 - 1.0 / step), 6)
                        if cash_div > 0:
                            div_actions.append(
                                CorpAction(
                                    symbol=sym,
                                    ex_date=d_iso,
                                    cash_dividend=cash_div,
                                    split_ratio=1.0,
                                    source="tushare_us_div",
                                )
                            )
            prev_af = af
            prev_d_iso = d_iso

    all_actions = split_actions + div_actions
    summary = {
        "symbol": sym,
        "splice_fixes": [(d, sc) for _, d, sc in splice_events],
        "splits": [(a.ex_date, a.split_ratio) for a in split_actions],
        "dividends": len(div_actions),
    }
    return repaired, all_actions, summary


# ---------------------------------------------------------------------------
# Local Parquet Macro & Factor Store
# ---------------------------------------------------------------------------


def _atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.write_parquet(tmp, compression="zstd")
    os.replace(tmp, path)


class MacroDataStore:
    """Atomic Zstd Parquet archive for non-OHLCV Tushare macro, ETF share/NAV, and factor tables.

    All OHLCV K-lines live strictly in `MarketDataStore` (`cache/bars/`). `MacroDataStore` reads
    daily prices from `MarketDataStore` (falling back to legacy `macro/` tables only for offline tests).
    """

    def __init__(self, data_dir: Path, market_store: MarketDataStore | None = None) -> None:
        self.data_dir = data_dir
        self.root = data_dir / "macro"
        self.root.mkdir(parents=True, exist_ok=True)
        self._market_store = market_store

    def _get_market_store(self) -> MarketDataStore | None:
        if self._market_store is not None:
            return self._market_store
        state_path = self.data_dir / "cairn_state.sqlite"
        if state_path.is_file():
            self._market_store = MarketDataStore(self.data_dir, StateDatabase(state_path))
            return self._market_store
        return None

    def _load_cache_day_bars(
        self,
        symbol: str,
        *,
        market: Market = Market.CN,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        adjust: AdjustMode = AdjustMode.NONE,
    ) -> list[Bar]:
        """Read daily bars from the unified `MarketDataStore` (`cache/bars/`)."""
        sym = symbol.upper().strip()
        store = self._get_market_store()
        if store is not None:
            return store.load_bars(
                sym,
                Period.DAY,
                start_dt,
                end_dt,
                TradeSessionFilter.INTRADAY,
                adjust,
            )
        # Lightweight Parquet-only read when no cairn_state.sqlite exists yet (e.g. unit tests)
        sym_dir = self.data_dir / "cache" / "bars" / market.value / Period.DAY.value / TradeSessionFilter.INTRADAY.value / sym
        if not sym_dir.is_dir():
            return []
        files = sorted(sym_dir.glob("*.parquet"))
        if not files:
            return []
        df = pl.concat([pl.read_parquet(p) for p in files], how="diagonal_relaxed").sort("timestamp")
        bars: list[Bar] = []
        for r in df.iter_rows(named=True):
            ts = r["timestamp"]
            if start_dt is not None and ts < start_dt:
                continue
            if end_dt is not None and ts > end_dt:
                continue
            bars.append(
                Bar(
                    symbol=sym,
                    market=market,
                    period=Period.DAY,
                    timestamp=ts,
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=int(r["volume"]),
                    raw_volume=int(r["raw_volume"]),
                    turnover=float(r["turnover"]),
                    session=str(r.get("session") or "Intraday"),
                )
            )
        return bars

    def _read_daily_close_map(
        self,
        symbol: str,
        *,
        market: Market = Market.CN,
        legacy_table: str | None = None,
    ) -> dict[str, float]:
        """Return `{YYYYMMDD: raw_close}` from unified `cache/bars/` (with legacy fallback)."""
        tz = MARKET_TIMEZONES[market]
        bars = self._load_cache_day_bars(symbol, market=market, adjust=AdjustMode.NONE)
        if bars:
            out: dict[str, float] = {}
            for b in bars:
                if b.close > 0:
                    out[b.timestamp.astimezone(tz).strftime("%Y%m%d")] = float(b.close)
            if out:
                return out
        if legacy_table:
            legacy_df = self.read_table(legacy_table, symbol)
            if legacy_df is not None and not legacy_df.is_empty():
                out = {}
                for r in legacy_df.iter_rows(named=True):
                    td = str(r.get("trade_date") or "")[:8]
                    c = r.get("close")
                    if len(td) == 8 and c is not None and float(c) > 0:
                        out[td] = float(c)
                return out
        return {}

    def sync_etf_corp_actions_from_nav(
        self,
        state_db: StateDatabase,
        store: MarketDataStore,
        symbols: list[str] | None = None,
    ) -> dict[str, int]:
        """Derive CN ETF dividend/split `CorpAction` rows from cached `fund_nav` + unified `cache/bars/`."""
        nav_dir = self.root / "fund_nav"
        if not nav_dir.is_dir():
            return {}
        target_syms = (
            [s.upper().strip() for s in symbols if s.strip()]
            if symbols is not None
            else sorted(p.stem.upper() for p in nav_dir.glob("*.parquet"))
        )
        tz = MARKET_TIMEZONES[Market.CN]
        counts: dict[str, int] = {}
        for sym in target_syms:
            # Prefer authoritative exchange-aligned `tushare_fund_adj` over NAV-inferred records
            if any(a.source == "tushare_fund_adj" for a in state_db.get_corp_actions(sym)):
                counts[sym] = 0
                continue
            nav_df = self.read_table("fund_nav", sym)
            if nav_df is None or nav_df.is_empty():
                continue
            bars = store.load_bars(sym, Period.DAY, None, None, TradeSessionFilter.INTRADAY, AdjustMode.NONE)
            close_by_d = {
                b.timestamp.astimezone(tz).strftime("%Y%m%d"): float(b.close)
                for b in bars
                if b.close > 0
            }
            if not close_by_d:
                close_by_d = self._read_daily_close_map(sym, market=Market.CN, legacy_table="fund_daily")
            actions = fund_nav_to_corp_actions(sym, nav_df.to_dicts(), close_by_d)
            if actions:
                state_db.upsert_corp_actions(actions)
            counts[sym] = len(actions)
        return counts

    def table_path(self, category: str, name: str) -> Path:
        safe = name.upper().replace("/", "_")
        return self.root / category / f"{safe}.parquet"

    def upsert_rows(
        self,
        category: str,
        name: str,
        rows: list[dict[str, Any]],
        *,
        unique_cols: list[str],
        sort_col: str = "trade_date",
    ) -> int:
        """Upsert row dicts into a Zstd Parquet table atomically and return total cached rows."""
        if not rows:
            return 0
        new_df = pl.from_dicts(rows, infer_schema_length=len(rows))
        path = self.table_path(category, name)
        if path.exists():
            existing = pl.read_parquet(path)
            merged = pl.concat([existing, new_df], how="diagonal_relaxed")
        else:
            merged = new_df
        valid_unique = [c for c in unique_cols if c in merged.columns]
        if valid_unique:
            merged = merged.unique(subset=valid_unique, keep="last")
        if sort_col in merged.columns:
            merged = merged.sort(sort_col)
        _atomic_write_parquet(merged, path)
        return merged.height

    def read_table(self, category: str, name: str) -> pl.DataFrame | None:
        path = self.table_path(category, name)
        if not path.exists():
            return None
        return pl.read_parquet(path)

    def read_sync_state(self) -> dict[str, Any]:
        p = self.root / "tushare_sync_state.json"
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def get_freshness_summary(self) -> dict[str, Any]:
        """Return latest observed date/month across core `macro/` datasets (0 API calls)."""

        def _table_latest(category: str, name: str, col: str, *, require_non_null: str | None = None) -> str | None:
            df = self.read_table(category, name)
            if df is None or df.is_empty() or col not in df.columns:
                return None
            if require_non_null and require_non_null in df.columns:
                df = df.filter(pl.col(require_non_null).is_not_null())
                if df.is_empty():
                    return None
            val = df[col].cast(pl.String).drop_nulls().max()
            if not val:
                return None
            s = str(val).strip()
            if len(s) == 8 and s.isdigit():
                return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
            if len(s) == 6 and s.isdigit():
                return f"{s[:4]}-{s[4:6]}"
            return s

        def _dir_latest_stats(category: str, col: str) -> dict[str, Any]:
            d = self.root / category
            if not d.is_dir():
                return {"files": 0, "min_latest": None, "max_latest": None}
            latests: list[str] = []
            files = sorted(d.glob("*.parquet"))
            for p in files:
                v = _table_latest(category, p.stem, col)
                if v:
                    latests.append(v)
            return {
                "files": len(files),
                "min_latest": min(latests) if latests else None,
                "max_latest": max(latests) if latests else None,
            }

        return {
            "csi300_float_mv": _table_latest("index_dailybasic", "000300.SH", "trade_date", require_non_null="float_mv"),
            "csi300_pe_ttm": _table_latest("index_dailybasic", "000300.SH", "trade_date", require_non_null="pe_ttm"),
            "csi300_etf_shares": {
                meta["ts_code"]: _table_latest("fund_share", meta["ts_code"], "trade_date")
                for meta in TOP_CSI300_ETFS
            },
            "fund_share": _dir_latest_stats("fund_share", "trade_date"),
            "fund_nav": _dir_latest_stats("fund_nav", "nav_date"),
            "index_dailybasic": _dir_latest_stats("index_dailybasic", "trade_date"),
            "daily_basic": _dir_latest_stats("daily_basic", "trade_date"),
            "sw_daily": _dir_latest_stats("sw_daily", "trade_date"),
            "us_daily_adj": _dir_latest_stats("us_daily_adj", "trade_date"),
            "flows": {
                "moneyflow_hsgt": _table_latest("flows", "MONEYFLOW_HSGT", "trade_date"),
                "margin": _table_latest("flows", "MARGIN", "trade_date"),
            },
            "cn_macro": {
                "CN10Y": _table_latest("macro", "CN10Y", "trade_date"),
                "CN2Y": _table_latest("macro", "CN2Y", "trade_date"),
                "CN_M": _table_latest("macro", "CN_M", "month"),
                "SF_MONTH": _table_latest("macro", "SF_MONTH", "month"),
                "CN_CPI": _table_latest("macro", "CN_CPI", "month"),
                "CN_PPI": _table_latest("macro", "CN_PPI", "month"),
                "CN_PMI": _table_latest("macro", "CN_PMI", "month"),
                "SHIBOR": _table_latest("macro", "SHIBOR", "date"),
                "HIBOR": _table_latest("macro", "HIBOR", "date"),
                "USDCNH": _table_latest("macro", "USDCNH", "trade_date"),
            },
            "us_macro": {
                "US_TYCR": _table_latest("macro", "US_TYCR", "date"),
                "US_TRYCR": _table_latest("macro", "US_TRYCR", "date"),
                "US_TBR": _table_latest("macro", "US_TBR", "date"),
                "US_FRED_DFF": _table_latest("macro", "US_FRED_DFF", "date"),
                "US_FRED_T5YIFR": _table_latest("macro", "US_FRED_T5YIFR", "date"),
                "US_FRED_VIXCLS": _table_latest("macro", "US_FRED_VIXCLS", "date"),
                "US_FOMC_STATEMENTS": _table_latest("macro", "US_FOMC_STATEMENTS", "date"),
            },
            "market": {
                "DAILY_INFO_SSE": _table_latest("market", "DAILY_INFO_SSE", "trade_date"),
                "SZ_DAILY_INFO": _table_latest("market", "SZ_DAILY_INFO", "trade_date"),
            },
            "trade_cal": _table_latest("meta", "TRADE_CAL", "cal_date"),
        }

    def build_csi300_etf_ratio_report(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        etfs: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Compute daily time series of Top CSI 300 ETFs combined market cap / CSI 300 float market cap."""
        target_etfs = etfs or TOP_CSI300_ETFS
        idx_basic = self.read_table("index_dailybasic", "000300.SH")
        idx_close_map = self._read_daily_close_map("000300.SH", market=Market.CN, legacy_table="index_daily")

        if idx_basic is None or idx_basic.is_empty():
            return {
                "ready": False,
                "message": "尚未拉取沪深300（000300.SH）流通市值历史数据，请先执行 Tushare 宏观归档同步。",
                "etfs": target_etfs,
                "summary": None,
                "series": [],
                "sync_state": self.read_sync_state(),
            }

        # Map trade_date -> index float_mv (亿元), total_mv (亿元), pe_ttm, pb, close
        idx_map: dict[str, dict[str, float | None]] = {}
        for r in idx_basic.iter_rows(named=True):
            td = str(r.get("trade_date") or "")[:8]
            if len(td) != 8:
                continue
            fmv = r.get("float_mv")
            tmv = r.get("total_mv")
            if fmv is None or float(fmv) <= 0:
                continue
            idx_map[td] = {
                "float_mv_yi": float(fmv) / 1e8,
                "total_mv_yi": (float(tmv) / 1e8) if tmv is not None else None,
                "pe_ttm": float(r["pe_ttm"]) if r.get("pe_ttm") is not None else None,
                "pb": float(r["pb"]) if r.get("pb") is not None else None,
                "close": idx_close_map.get(td),
            }

        # For each ETF, build trade_date -> market cap in 亿元 = (fd_share [万份] / 10000) * unit_nav [元]
        # Fallback to unified MarketDataStore close when unit_nav is missing on a given trade_date.
        etf_mv_maps: dict[str, dict[str, float]] = {}
        etf_share_maps: dict[str, dict[str, float]] = {}
        etf_nav_maps: dict[str, dict[str, float]] = {}
        etf_coverage: list[dict[str, Any]] = []

        for meta in target_etfs:
            code = meta["ts_code"]
            share_df = self.read_table("fund_share", code)
            nav_df = self.read_table("fund_nav", code)

            nav_map: dict[str, float] = dict(
                self._read_daily_close_map(code, market=Market.CN, legacy_table="fund_daily")
            )
            if nav_df is not None and not nav_df.is_empty():
                # Prefer official unit_nav over market close when available
                for r in nav_df.iter_rows(named=True):
                    td = str(r.get("nav_date") or r.get("end_date") or "")[:8]
                    if td and r.get("unit_nav") is not None:
                        nav_map[td] = float(r["unit_nav"])

            mv_map: dict[str, float] = {}
            sh_map: dict[str, float] = {}
            if share_df is not None and not share_df.is_empty():
                for r in share_df.iter_rows(named=True):
                    td = str(r.get("trade_date") or "")[:8]
                    sh = r.get("fd_share")
                    if not td or sh is None:
                        continue
                    sh_wan = float(sh)
                    if sh_wan <= 0:
                        continue
                    sh_map[td] = sh_wan / 1e4  # 亿份
                    px = nav_map.get(td)
                    if px is not None and px > 0:
                        mv_map[td] = (sh_wan / 1e4) * px  # 亿元

            etf_mv_maps[code] = mv_map
            etf_share_maps[code] = sh_map
            etf_nav_maps[code] = nav_map
            dates_sorted = sorted(mv_map.keys())
            sh_dates_sorted = sorted(sh_map.keys())
            etf_coverage.append(
                {
                    **meta,
                    "count": len(dates_sorted),
                    "earliest_date": f"{dates_sorted[0][:4]}-{dates_sorted[0][4:6]}-{dates_sorted[0][6:8]}"
                    if dates_sorted
                    else None,
                    "latest_date": f"{dates_sorted[-1][:4]}-{dates_sorted[-1][4:6]}-{dates_sorted[-1][6:8]}"
                    if dates_sorted
                    else None,
                    "latest_share_date": (
                        f"{sh_dates_sorted[-1][:4]}-{sh_dates_sorted[-1][4:6]}-{sh_dates_sorted[-1][6:8]}"
                        if sh_dates_sorted
                        else None
                    ),
                    "latest_mv_yi": round(mv_map[dates_sorted[-1]], 2) if dates_sorted else None,
                    "latest_share_yi": round(sh_map[sh_dates_sorted[-1]], 2) if sh_dates_sorted else None,
                }
            )

        # Forward-fill last known ETF shares on trading days where exchange fund_share lags by 1 day
        # (SSE/SZSE publish T-day ETF shares on T+1 morning), marking them to today's price when available.
        all_dates = sorted(idx_map.keys())
        start_cmp = start_date.replace("-", "")[:8] if start_date else None
        end_cmp = end_date.replace("-", "")[:8] if end_date else None

        last_known_mv: dict[str, float] = {}
        last_known_share: dict[str, float] = {}
        series: list[dict[str, Any]] = []

        for td in all_dates:
            for meta in target_etfs:
                code = meta["ts_code"]
                if td in etf_share_maps[code]:
                    last_known_share[code] = etf_share_maps[code][td]
                if td in etf_mv_maps[code]:
                    last_known_mv[code] = etf_mv_maps[code][td]
                elif code in last_known_share:
                    px = etf_nav_maps[code].get(td)
                    if px is not None and px > 0:
                        last_known_mv[code] = last_known_share[code] * px

            if not last_known_mv:
                continue

            if start_cmp and td < start_cmp:
                continue
            if end_cmp and td > end_cmp:
                continue

            idx_row = idx_map[td]
            float_mv_yi = float(idx_row["float_mv_yi"] or 0.0)
            if float_mv_yi <= 0:
                continue

            breakdown: dict[str, float] = {}
            etf_sum_yi = 0.0
            for meta in target_etfs:
                code = meta["ts_code"]
                val = last_known_mv.get(code, 0.0)
                breakdown[code] = round(val, 2)
                etf_sum_yi += val

            ratio_pct = (etf_sum_yi / float_mv_yi) * 100.0
            total_mv_yi = idx_row["total_mv_yi"]
            total_ratio_pct = (etf_sum_yi / total_mv_yi * 100.0) if (total_mv_yi and total_mv_yi > 0) else None

            series.append(
                {
                    "date": f"{td[:4]}-{td[4:6]}-{td[6:8]}",
                    "etf_total_mv_yi": round(etf_sum_yi, 2),
                    "csi300_float_mv_yi": round(float_mv_yi, 2),
                    "csi300_total_mv_yi": round(total_mv_yi, 2) if total_mv_yi is not None else None,
                    "ratio_pct": round(ratio_pct, 4),
                    "total_mv_ratio_pct": round(total_ratio_pct, 4) if total_ratio_pct is not None else None,
                    "csi300_close": round(idx_row["close"], 2) if idx_row["close"] is not None else None,
                    "csi300_pe_ttm": round(idx_row["pe_ttm"], 2) if idx_row["pe_ttm"] is not None else None,
                    "breakdown": breakdown,
                }
            )

        if not series:
            return {
                "ready": False,
                "message": "所选区间内暂无已对齐的沪深300 ETF 与指数流通市值数据。",
                "etfs": etf_coverage,
                "summary": None,
                "series": [],
                "sync_state": self.read_sync_state(),
            }

        ratios = [pt["ratio_pct"] for pt in series]
        latest = series[-1]
        max_pt = max(series, key=lambda p: p["ratio_pct"])
        min_pt = min(series, key=lambda p: p["ratio_pct"])
        cur_ratio = latest["ratio_pct"]
        percentile = sum(1 for r in ratios if r <= cur_ratio) / len(ratios) * 100.0

        # 20-trading-day & 60-trading-day delta
        delta_20d = round(cur_ratio - series[-21]["ratio_pct"], 4) if len(series) > 20 else None
        delta_60d = round(cur_ratio - series[-61]["ratio_pct"], 4) if len(series) > 60 else None

        summary = {
            "latest_date": latest["date"],
            "earliest_date": series[0]["date"],
            "points_count": len(series),
            "latest_ratio_pct": latest["ratio_pct"],
            "latest_total_mv_ratio_pct": latest["total_mv_ratio_pct"],
            "latest_etf_total_mv_yi": latest["etf_total_mv_yi"],
            "latest_csi300_float_mv_yi": latest["csi300_float_mv_yi"],
            "latest_csi300_close": latest["csi300_close"],
            "latest_csi300_pe_ttm": latest["csi300_pe_ttm"],
            "percentile_pct": round(percentile, 1),
            "max_ratio_pct": max_pt["ratio_pct"],
            "max_ratio_date": max_pt["date"],
            "min_ratio_pct": min_pt["ratio_pct"],
            "min_ratio_date": min_pt["date"],
            "delta_20d_pct": delta_20d,
            "delta_60d_pct": delta_60d,
        }

        return {
            "ready": True,
            "message": None,
            "etfs": etf_coverage,
            "summary": summary,
            "series": series,
            "sync_state": self.read_sync_state(),
        }

    def get_csi300_ratio_series_map(self) -> dict[str, float]:
        """Return `{YYYY-MM-DD: ratio_pct}` map for strategy context injection (zero API calls)."""
        rep = self.build_csi300_etf_ratio_report()
        if not rep.get("ready"):
            return {}
        return {
            str(item["date"])[:10]: float(item["ratio_pct"])
            for item in rep.get("series") or []
            if item.get("date") and item.get("ratio_pct") is not None
        }

    def get_macro_all_weather_bundle(self) -> dict[str, Any]:
        """Build strictly point-in-time Chinese macro factor bundle from local `macro/` archive.

        Zero look-ahead publication lags:
        - Monthly M1 (`cn_m`) & Social Financing (`sf_month`): effective on the 18th of next month.
        - Daily CN 10Y Treasury yield (`yc_cb`), CSI 300 PE_TTM (`index_dailybasic`),
          and Top-4 CSI 300 ETF ratio: effective on exact trade date close.
        """
        ratio_map = self.get_csi300_ratio_series_map()
        idx_basic = self.read_table("index_dailybasic", "000300.SH")
        cn10y_df = self.read_table("macro", "CN10Y")
        cn_m_df = self.read_table("macro", "CN_M")
        sf_df = self.read_table("macro", "SF_MONTH")

        def _next_month_day(ym: str, day: int) -> str:
            y, m = int(ym[:4]), int(ym[4:6])
            m += 1
            if m > 12:
                m = 1
                y += 1
            return f"{y:04d}-{m:02d}-{day:02d}"

        # 1. Daily ERP = 100 / PE_TTM(000300.SH) - CN10Y(%)
        cn10y_map: dict[str, float] = {}
        if cn10y_df is not None and not cn10y_df.is_empty():
            for r in cn10y_df.iter_rows(named=True):
                d8 = str(r.get("trade_date") or "")[:8]
                y_val = r.get("yield")
                if len(d8) == 8 and y_val is not None:
                    cn10y_map[f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"] = float(y_val)

        erp_map: dict[str, float] = {}
        if idx_basic is not None and not idx_basic.is_empty() and cn10y_map:
            last_y: float | None = None
            yield_dates = sorted(cn10y_map.keys())
            y_idx = 0
            for r in idx_basic.sort("trade_date").iter_rows(named=True):
                d8 = str(r.get("trade_date") or "")[:8]
                pe = r.get("pe_ttm")
                if len(d8) != 8 or pe is None or float(pe) <= 0:
                    continue
                d_iso = f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"
                while y_idx < len(yield_dates) and yield_dates[y_idx] <= d_iso:
                    last_y = cn10y_map[yield_dates[y_idx]]
                    y_idx += 1
                if last_y is not None:
                    erp_map[d_iso] = round(100.0 / float(pe) - last_y, 4)

        # 2. Monthly M1 YoY 3-month acceleration (lagged to next month 18th)
        m1_accel_map: dict[str, float] = {}
        if cn_m_df is not None and not cn_m_df.is_empty():
            m1_hist: list[float] = []
            for r in cn_m_df.sort("month").iter_rows(named=True):
                ym = str(r.get("month") or "")[:6]
                m1 = r.get("m1_yoy")
                if len(ym) != 6 or m1 is None:
                    continue
                m1_hist.append(float(m1))
                if len(m1_hist) >= 4:
                    m1_accel_map[_next_month_day(ym, 18)] = round(m1_hist[-1] - m1_hist[-4], 4)

        # 3. Monthly Credit Impulse: 12M rolling SF increment YoY 3-month acceleration (lagged to next month 18th)
        credit_impulse_map: dict[str, float] = {}
        if sf_df is not None and not sf_df.is_empty():
            sf_inc: list[float] = []
            sf_yoy: list[float] = []
            for r in sf_df.sort("month").iter_rows(named=True):
                ym = str(r.get("month") or "")[:6]
                inc = r.get("inc_month")
                if len(ym) != 6 or inc is None:
                    continue
                sf_inc.append(float(inc))
                if len(sf_inc) >= 24:
                    prev12 = sum(sf_inc[-24:-12])
                    if prev12 > 0:
                        sf_yoy.append((sum(sf_inc[-12:]) / prev12 - 1.0) * 100.0)
                        if len(sf_yoy) >= 4:
                            credit_impulse_map[_next_month_day(ym, 18)] = round(sf_yoy[-1] - sf_yoy[-4], 4)

        # 4. Monthly Profit Scissors: CPI YoY - PPI YoY (lagged to next month 15th)
        cpi_df = self.read_table("macro", "CN_CPI")
        ppi_df = self.read_table("macro", "CN_PPI")
        scissors_map: dict[str, float] = {}
        if cpi_df is not None and not cpi_df.is_empty() and ppi_df is not None and not ppi_df.is_empty():
            cpi_by_m: dict[str, float] = {}
            for r in cpi_df.iter_rows(named=True):
                ym = str(r.get("month") or "")[:6]
                val = r.get("nt_yoy")
                if len(ym) == 6 and val is not None:
                    cpi_by_m[ym] = float(val)
            for r in ppi_df.sort("month").iter_rows(named=True):
                ym = str(r.get("month") or "")[:6]
                ppi_val = r.get("ppi_yoy")
                if len(ym) == 6 and ppi_val is not None and ym in cpi_by_m:
                    scissors_map[_next_month_day(ym, 15)] = round(cpi_by_m[ym] - float(ppi_val), 4)

        return {
            "erp_by_date": erp_map,
            "m1_accel_by_date": m1_accel_map,
            "credit_impulse_by_date": credit_impulse_map,
            "csi300_ratio_by_date": ratio_map,
            "cpi_ppi_scissors_by_date": scissors_map,
        }

    def get_etf_premium_map(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        """Build strictly point-in-time ETF secondary-market premium/discount series `{sym: {YYYY-MM-DD: prem}}`."""
        result: dict[str, dict[str, float]] = {}
        for raw_sym in symbols:
            sym = raw_sym.upper().strip()
            close_by_d = self._read_daily_close_map(sym, market=Market.CN, legacy_table="fund_daily")
            nav_df = self.read_table("fund_nav", sym)
            if not close_by_d or nav_df is None or nav_df.is_empty():
                continue
            nav_by_d: dict[str, float] = {}
            for r in nav_df.sort("nav_date").iter_rows(named=True):
                d8 = str(r.get("nav_date") or r.get("end_date") or "")[:8]
                u = r.get("unit_nav")
                if len(d8) == 8 and u is not None and float(u) > 0:
                    nav_by_d[d8] = float(u)
            if not nav_by_d:
                continue
            prem_map: dict[str, float] = {}
            last_nav: float | None = None
            for d8 in sorted(close_by_d.keys()):
                c = close_by_d[d8]
                if d8 in nav_by_d:
                    last_nav = nav_by_d[d8]
                if last_nav is not None and last_nav > 0:
                    prem = (c - last_nav) / last_nav
                    # Guard against occasional 100x unit-scale glitches between close and unit_nav
                    if -0.5 < prem < 0.5:
                        prem_map[f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"] = round(prem, 6)
            if prem_map:
                result[sym] = prem_map
        return result

    def load_etf_adjusted_day_bars(
        self,
        symbol: str,
        *,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        forward_adjust: bool = True,
    ) -> list[Bar]:
        """Load CN ETF/index daily Bars from unified `MarketDataStore` (`cache/bars/`) with dynamic forward adjust."""
        sym = symbol.upper().strip()
        kind = classify_cn_symbol(sym)

        # Primary: single source of truth `MarketDataStore` (`cache/bars/` + `corp_actions`)
        store = self._get_market_store()
        if store is not None:
            adj_mode = AdjustMode.FORWARD if forward_adjust else AdjustMode.NONE
            cached_bars = store.load_bars(
                sym,
                Period.DAY,
                start_dt,
                end_dt,
                TradeSessionFilter.INTRADAY,
                adj_mode,
            )
            if cached_bars:
                # If ETF has fund_nav but corp_actions was not yet seeded, apply fund_nav dynamically on the fly
                if forward_adjust and kind == "etf" and not store.state_db.get_corp_actions(sym):
                    nav_df = self.read_table("fund_nav", sym)
                    if nav_df is not None and not nav_df.is_empty():
                        tz = MARKET_TIMEZONES[Market.CN]
                        raw_df = store.load_bars_df(
                            sym,
                            Period.DAY,
                            start_dt,
                            end_dt,
                            TradeSessionFilter.INTRADAY,
                            AdjustMode.NONE,
                        )
                        if not raw_df.is_empty():
                            from cairn.data.storage import apply_forward_adjust

                            close_by_d = {
                                ts.astimezone(tz).strftime("%Y%m%d"): float(c)
                                for ts, c in zip(raw_df["timestamp"].to_list(), raw_df["close"].to_list())
                                if c and float(c) > 0
                            }
                            actions = fund_nav_to_corp_actions(sym, nav_df.to_dicts(), close_by_d)
                            if actions:
                                adj_df = apply_forward_adjust(raw_df, Market.CN, actions)
                                return [
                                    Bar(
                                        symbol=r["symbol"],
                                        market=Market(r["market"]),
                                        period=Period(r["period"]),
                                        timestamp=r["timestamp"],
                                        open=float(r["open"]),
                                        high=float(r["high"]),
                                        low=float(r["low"]),
                                        close=float(r["close"]),
                                        volume=int(r["volume"]),
                                        raw_volume=int(r["raw_volume"]),
                                        turnover=float(r["turnover"]),
                                        session=str(r["session"]),
                                    )
                                    for r in adj_df.iter_rows(named=True)
                                ]
                return cached_bars

        # Legacy offline fallback (only when unified cache has no bars for this symbol)
        daily_table = "index_daily" if kind == "index" else "fund_daily"
        daily_df = self.read_table(daily_table, sym)
        if daily_df is None or daily_df.is_empty():
            return []

        daily_rows = list(daily_df.sort("trade_date").iter_rows(named=True))
        close_by_d: dict[str, float] = {}
        for r in daily_rows:
            d8 = str(r.get("trade_date") or "")[:8]
            c = r.get("close")
            if len(d8) == 8 and c is not None and float(c) > 0:
                close_by_d[d8] = float(c)

        adj_map: dict[str, float] = {}
        if forward_adjust and kind == "etf":
            nav_df = self.read_table("fund_nav", sym)
            if nav_df is not None and not nav_df.is_empty():
                raw_pairs: list[tuple[str, float]] = []
                for r in nav_df.sort("nav_date").iter_rows(named=True):
                    d8 = str(r.get("nav_date") or r.get("end_date") or "")[:8]
                    u = r.get("unit_nav")
                    a = r.get("adj_nav")
                    if len(d8) == 8 and u is not None and a is not None and float(u) > 0 and float(a) > 0:
                        raw_pairs.append((d8, float(a) / float(u)))

                prev_af: float | None = None
                prev_d8: str | None = None
                for d8, af in raw_pairs:
                    if prev_af is not None and prev_af > 0:
                        af_ratio = af / prev_af
                        if af_ratio < 0.3 or af_ratio > 3.0:
                            c_now = close_by_d.get(d8)
                            c_prev = close_by_d.get(prev_d8 or "")
                            px_ratio = (c_now / c_prev) if (c_now and c_prev and c_prev > 0) else 1.0
                            if not (0.7 <= af_ratio * px_ratio <= 1.3):
                                continue
                    adj_map[d8] = af
                    prev_af = af
                    prev_d8 = d8

        latest_af = 1.0
        if adj_map:
            latest_af = adj_map[max(adj_map.keys())] or 1.0

        tz = MARKET_TIMEZONES[Market.CN]
        bars: list[Bar] = []
        last_af: float | None = None
        for r in daily_rows:
            d8 = str(r.get("trade_date") or "")[:8]
            if len(d8) != 8:
                continue
            if d8 in adj_map:
                last_af = adj_map[d8]
            o, h, l_px, c = r.get("open"), r.get("high"), r.get("low"), r.get("close")
            if o is None or h is None or l_px is None or c is None:
                continue
            o_f, h_f, l_f, c_f = float(o), float(h), float(l_px), float(c)
            if o_f <= 0 or c_f <= 0:
                continue

            scale = (last_af / latest_af) if (forward_adjust and adj_map and last_af is not None) else 1.0
            try:
                local_dt = datetime(int(d8[:4]), int(d8[4:6]), int(d8[6:8]), 9, 30, tzinfo=tz)
            except ValueError:
                continue
            ts_utc = local_dt.astimezone(timezone.utc)
            if start_dt is not None and ts_utc < start_dt:
                continue
            if end_dt is not None and ts_utc > end_dt:
                continue

            raw_v = int(float(r.get("vol") or 0.0))
            amt_yuan = float(r.get("amount") or 0.0) * 1000.0
            bars.append(
                Bar(
                    symbol=sym,
                    market=Market.CN,
                    period=Period.DAY,
                    timestamp=ts_utc,
                    open=round(o_f * scale, 4),
                    high=round(h_f * scale, 4),
                    low=round(l_f * scale, 4),
                    close=round(c_f * scale, 4),
                    volume=raw_v * 100,
                    raw_volume=raw_v,
                    turnover=amt_yuan,
                    session="Intraday",
                )
            )
        return bars

    def load_us_adj_day_bars(
        self,
        symbol: str,
        *,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
    ) -> list[Bar]:
        """Load total-return forward-adjusted US daily Bars from local `macro/us_daily_adj/` (0 API calls)."""
        sym = symbol.upper().strip()
        if not sym.endswith(".US"):
            sym = f"{sym}.US"
        ts_code = sym[:-3]
        df = self.read_table("us_daily_adj", sym)
        if df is None or df.is_empty():
            df = self.read_table("us_daily_adj", ts_code)
        if df is None or df.is_empty():
            return []

        tz = MARKET_TIMEZONES[Market.US]
        raw_rows: list[tuple[str, datetime, float, float, float, float, float | None, int, float]] = []
        for r in df.sort("trade_date").iter_rows(named=True):
            d8 = str(r.get("trade_date") or "")[:8]
            if len(d8) != 8 or not d8.isdigit():
                continue
            o, h, lo, c = r.get("open"), r.get("high"), r.get("low"), r.get("close")
            if o is None or h is None or lo is None or c is None:
                continue
            try:
                o_f, h_f, lo_f, c_f = float(o), float(h), float(lo), float(c)
            except (TypeError, ValueError):
                continue
            if c_f <= 0 or o_f <= 0:
                continue
            try:
                local_dt = datetime(int(d8[:4]), int(d8[4:6]), int(d8[6:8]), 0, 0, tzinfo=tz)
            except ValueError:
                continue
            ts_utc = local_dt.astimezone(timezone.utc)
            pc_raw = r.get("pre_close")
            pc_f = float(pc_raw) if (pc_raw is not None and float(pc_raw) > 0) else None
            vol_sh = max(0, int(round(float(r.get("vol") or 0.0))))
            amt = max(0.0, float(r.get("amount") or 0.0))
            raw_rows.append((d8, ts_utc, o_f, h_f, lo_f, c_f, pc_f, vol_sh, amt))

        # Guard against Tushare upstream partial-batch split glitches (where a recent split is applied
        # to newer rows so `row.pre_close != prev_row.close` by a clean split factor, e.g. SOXX 2026-11-02).
        n = len(raw_rows)
        scales = [1.0] * n
        for i in range(1, n):
            prev_c = raw_rows[i - 1][5]
            cur_c = raw_rows[i][5]
            cur_pc = raw_rows[i][6]
            if cur_pc is not None and prev_c > 0 and cur_c > 0:
                # Only trust `pre_close` when it is consistent with the current bar's close
                if 0.70 <= (cur_c / cur_pc) <= 1.35:
                    ratio = cur_pc / prev_c
                    if ratio < 0.85 or ratio > 1.18:
                        for k in range(i):
                            scales[k] *= ratio

        bars: list[Bar] = []
        for (_d8, ts_utc, o_f, h_f, lo_f, c_f, _pc_f, vol_sh, amt), sc in zip(raw_rows, scales):
            if start_dt is not None and ts_utc < start_dt:
                continue
            if end_dt is not None and ts_utc > end_dt:
                continue
            adj_vol = max(0, int(round(vol_sh / sc))) if sc > 0 else vol_sh
            bars.append(
                Bar(
                    symbol=sym,
                    market=Market.US,
                    period=Period.DAY,
                    timestamp=ts_utc,
                    open=round(o_f * sc, 4),
                    high=round(h_f * sc, 4),
                    low=round(lo_f * sc, 4),
                    close=round(c_f * sc, 4),
                    volume=adj_vol,
                    raw_volume=adj_vol,
                    turnover=round(amt, 2),
                    session="normal",
                )
            )
        return bars

    def get_us_macro_bundle(self) -> dict[str, dict[str, float]]:
        """Build strictly point-in-time US macro factor bundle from local `macro/` archive (0 API calls).

        Daily zero-lookahead series (keyed by `YYYY-MM-DD`):
        - `dy2_60d_by_date`: 2Y US Treasury nominal yield 60-trading-day change (pp)
        - `dy10_60d_by_date`: 10Y US Treasury nominal yield 60-trading-day change (pp)
        - `dreal10_60d_by_date`: 10Y TIPS real yield 60-trading-day change (pp)
        - `breakeven10_by_date`: 10Y Breakeven Inflation = Nominal 10Y - TIPS 10Y (%)
        - `dslope_10_2_60d_by_date`: 10Y-2Y curve slope 60-trading-day change (pp)
        - `tbr_slope_by_date`: 52W T-Bill - 4W T-Bill curve slope (Fed pivot proxy, pp)
        - `credit_ratio_mom60_by_date`: HYG/IEF 60-trading-day momentum (credit risk appetite)
        """
        tycr = self.read_table("macro", "US_TYCR")
        trycr = self.read_table("macro", "US_TRYCR")
        tbr = self.read_table("macro", "US_TBR")

        def _fmt8(d8: str) -> str:
            return f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"

        dy2_60d: dict[str, float] = {}
        dy10_60d: dict[str, float] = {}
        dslope_10_2_60d: dict[str, float] = {}
        y10_by_d: dict[str, float] = {}
        if tycr is not None and not tycr.is_empty():
            d_col = "date" if "date" in tycr.columns else "trade_date"
            rows = list(tycr.sort(d_col).iter_rows(named=True))
            y2_hist: list[tuple[str, float]] = []
            y10_hist: list[tuple[str, float]] = []
            s_hist: list[tuple[str, float]] = []
            for r in rows:
                d8 = str(r.get(d_col) or "")[:8]
                if len(d8) != 8:
                    continue
                d_iso = _fmt8(d8)
                v2, v10 = r.get("y2"), r.get("y10")
                if v2 is not None:
                    y2_hist.append((d_iso, float(v2)))
                    if len(y2_hist) > 60:
                        dy2_60d[d_iso] = round(y2_hist[-1][1] - y2_hist[-61][1], 4)
                if v10 is not None:
                    f10 = float(v10)
                    y10_by_d[d_iso] = f10
                    y10_hist.append((d_iso, f10))
                    if len(y10_hist) > 60:
                        dy10_60d[d_iso] = round(y10_hist[-1][1] - y10_hist[-61][1], 4)
                if v2 is not None and v10 is not None:
                    s_hist.append((d_iso, float(v10) - float(v2)))
                    if len(s_hist) > 60:
                        dslope_10_2_60d[d_iso] = round(s_hist[-1][1] - s_hist[-61][1], 4)

        dreal10_60d: dict[str, float] = {}
        breakeven10: dict[str, float] = {}
        if trycr is not None and not trycr.is_empty():
            d_col = "date" if "date" in trycr.columns else "trade_date"
            r10_hist: list[tuple[str, float]] = []
            for r in trycr.sort(d_col).iter_rows(named=True):
                d8 = str(r.get(d_col) or "")[:8]
                v10 = r.get("y10")
                if len(d8) != 8 or v10 is None:
                    continue
                d_iso = _fmt8(d8)
                fr10 = float(v10)
                r10_hist.append((d_iso, fr10))
                if len(r10_hist) > 60:
                    dreal10_60d[d_iso] = round(r10_hist[-1][1] - r10_hist[-61][1], 4)
                if d_iso in y10_by_d:
                    breakeven10[d_iso] = round(y10_by_d[d_iso] - fr10, 4)

        tbr_slope: dict[str, float] = {}
        if tbr is not None and not tbr.is_empty():
            d_col = "date" if "date" in tbr.columns else "trade_date"
            for r in tbr.sort(d_col).iter_rows(named=True):
                d8 = str(r.get(d_col) or "")[:8]
                w4, w52 = r.get("w4_ce"), r.get("w52_ce")
                if len(d8) == 8 and w4 is not None and w52 is not None:
                    tbr_slope[_fmt8(d8)] = round(float(w52) - float(w4), 4)

        credit_mom60: dict[str, float] = {}
        hyg_bars = self.load_us_adj_day_bars("HYG.US")
        ief_bars = self.load_us_adj_day_bars("IEF.US")
        if hyg_bars and ief_bars:
            tz_us = MARKET_TIMEZONES[Market.US]
            hyg_map = {b.timestamp.astimezone(tz_us).strftime("%Y-%m-%d"): b.close for b in hyg_bars if b.close > 0}
            ief_map = {b.timestamp.astimezone(tz_us).strftime("%Y-%m-%d"): b.close for b in ief_bars if b.close > 0}
            common_d = sorted(set(hyg_map.keys()) & set(ief_map.keys()))
            ratios = [hyg_map[d] / ief_map[d] for d in common_d]
            for i in range(60, len(common_d)):
                if ratios[i - 60] > 0:
                    credit_mom60[common_d[i]] = round((ratios[i] / ratios[i - 60] - 1.0) * 100.0, 4)

        return {
            "dy2_60d_by_date": dy2_60d,
            "dy10_60d_by_date": dy10_60d,
            "dreal10_60d_by_date": dreal10_60d,
            "breakeven10_by_date": breakeven10,
            "dslope_10_2_60d_by_date": dslope_10_2_60d,
            "tbr_slope_by_date": tbr_slope,
            "credit_ratio_mom60_by_date": credit_mom60,
        }

    def get_gold_macro_bundle(self) -> dict[str, Any]:
        """Build strictly point-in-time Gold macro + Gemini Decisions API bundle (0 API calls).

        Extends `get_us_macro_bundle()` with:
        - `y2_minus_dff_by_date`: 2Y Treasury - Effective Fed Funds Rate (DFF lagged 1 day for zero look-ahead)
        - `dt5yifr_60d_by_date`: 5Y5Y Forward Inflation Expectation 60-trading-day change (pp)
        - `dbe10_60d_by_date`: 10Y Breakeven Inflation 60-trading-day change (graceful fallback when FRED absent)
        - `decisions_by_date`: Point-in-time Gemini Decision 1 scores keyed by `YYYY-MM-DD`
          (combining official FOMC statement decisions and high-impact Jin10 macro radar decisions)
        """
        from bisect import bisect_right

        base = self.get_us_macro_bundle()

        def _fmt8(raw_d: Any) -> str | None:
            s = str(raw_d or "").replace("-", "").strip()[:8]
            if len(s) != 8 or not s.isdigit():
                return None
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}"

        # 1. 2Y Treasury - Effective Fed Funds Rate (strictly lagging DFF by +1 calendar day)
        tycr = self.read_table("macro", "US_TYCR")
        dff_df = self.read_table("macro", "US_FRED_DFF")
        y2_minus_dff: dict[str, float] = {}
        if tycr is not None and not tycr.is_empty() and dff_df is not None and not dff_df.is_empty():
            dff_pairs: list[tuple[str, float]] = []
            for r in dff_df.sort("date").iter_rows(named=True):
                d_iso = _fmt8(r.get("date"))
                v = r.get("value")
                if d_iso and v is not None:
                    try:
                        eff_d = (datetime.strptime(d_iso, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                        dff_pairs.append((eff_d, float(v)))
                    except ValueError:
                        continue
            if dff_pairs:
                dff_dates = [p[0] for p in dff_pairs]
                dff_vals = [p[1] for p in dff_pairs]
                d_col = "date" if "date" in tycr.columns else "trade_date"
                for r in tycr.sort(d_col).iter_rows(named=True):
                    d_iso = _fmt8(r.get(d_col))
                    v2 = r.get("y2")
                    if d_iso and v2 is not None:
                        pos = bisect_right(dff_dates, d_iso) - 1
                        if pos >= 0:
                            y2_minus_dff[d_iso] = round(float(v2) - dff_vals[pos], 4)

        # 2. 5Y5Y Forward Inflation Expectation 60-trading-day change
        t5_df = self.read_table("macro", "US_FRED_T5YIFR")
        dt5yifr_60d: dict[str, float] = {}
        if t5_df is not None and not t5_df.is_empty():
            t5_hist: list[tuple[str, float]] = []
            for r in t5_df.sort("date").iter_rows(named=True):
                d_iso = _fmt8(r.get("date"))
                v = r.get("value")
                if d_iso and v is not None:
                    t5_hist.append((d_iso, float(v)))
                    if len(t5_hist) > 60:
                        dt5yifr_60d[d_iso] = round(t5_hist[-1][1] - t5_hist[-61][1], 4)

        # 3. 10Y Breakeven Inflation 60-trading-day change (offline Tushare fallback)
        be10 = base.get("breakeven10_by_date") or {}
        be_dates = sorted(be10.keys())
        dbe10_60d: dict[str, float] = {}
        for i in range(60, len(be_dates)):
            dbe10_60d[be_dates[i]] = round(be10[be_dates[i]] - be10[be_dates[i - 60]], 4)

        # 4. Point-in-time Gemini Decision 1 scores (FOMC statements + archived Jin10 high-impact events)
        decisions_by_date: dict[str, dict[str, Any]] = {}
        dec_df = self.read_table("macro", "US_GOLD_DECISIONS")
        if dec_df is not None and not dec_df.is_empty():
            for r in dec_df.sort("date").iter_rows(named=True):
                d_iso = _fmt8(r.get("date"))
                if not d_iso:
                    continue
                decisions_by_date[d_iso] = {
                    "date": d_iso,
                    "source": str(r.get("source") or "fomc"),
                    "hawk_dove_score": float(r["hawk_dove_score"]) if r.get("hawk_dove_score") is not None else 2.0,
                    "marginal_shift_score": (
                        float(r["marginal_shift_score"]) if r.get("marginal_shift_score") is not None else 2.0
                    ),
                    "is_dovish_for_gold": (
                        float(r["is_dovish_for_gold"]) if r.get("is_dovish_for_gold") is not None else 0.5
                    ),
                    "rate_hike_risk": float(r["rate_hike_risk"]) if r.get("rate_hike_risk") is not None else 0.0,
                    "easing_signal": float(r["easing_signal"]) if r.get("easing_signal") is not None else 0.0,
                    "inflation_alarm": float(r["inflation_alarm"]) if r.get("inflation_alarm") is not None else 0.0,
                    "turned_more_dovish": (
                        float(r["turned_more_dovish"]) if r.get("turned_more_dovish") is not None else 0.0
                    ),
                    "turned_more_hawkish": (
                        float(r["turned_more_hawkish"]) if r.get("turned_more_hawkish") is not None else 0.0
                    ),
                    "geopolitical_tail_risk": (
                        float(r["geopolitical_tail_risk"]) if r.get("geopolitical_tail_risk") is not None else 0.0
                    ),
                }

        return {
            **base,
            "y2_minus_dff_by_date": y2_minus_dff,
            "dt5yifr_60d_by_date": dt5yifr_60d,
            "dbe10_60d_by_date": dbe10_60d,
            "decisions_by_date": decisions_by_date,
        }


# ---------------------------------------------------------------------------
# Cache-First Tushare Single-Symbol Syncer & Resumable Archive Engine
# ---------------------------------------------------------------------------


def _last_weekday(d: date) -> date:
    """Snap Saturday/Sunday back to Friday; leave Monday..Friday unchanged."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d - timedelta(days=2)
    return d


def is_window_covered_locally(
    w_start: date,
    w_end: date,
    cov_earliest: date | None,
    cov_latest: date | None,
) -> bool:
    """Return True if `[w_start, w_end]` is already covered by local cache (zero API needed).

    Snaps weekend `w_end` (Sat/Sun) back to Friday so a Friday close covers the weekend,
    while never silently skipping new weekday trading sessions (Mon..Fri).
    """
    if cov_earliest is None or cov_latest is None:
        return False
    eff_end = _last_weekday(w_end)
    return w_start >= cov_earliest and eff_end <= cov_latest


class TushareArchiveState:
    """Atomic JSON checkpoint (`data/macro/tushare_sync_state.json`) for resumable multi-phase pulls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "current_phase": None,
            "completed_keys": [],
            "failed_keys": {},
            "stats": {"requests": 0, "rate_limit_hits": 0, "bars_saved": 0},
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass
        self._done: set[str] = set(self.data.get("completed_keys") or [])

    def is_done(self, key: str) -> bool:
        return key in self._done

    def mark_done(self, key: str, client: TushareHttpClient, bars_added: int = 0) -> None:
        self._done.add(key)
        self.data["completed_keys"] = sorted(self._done)
        self.data.get("failed_keys", {}).pop(key, None)
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.data["stats"]["requests"] = client.total_requests
        self.data["stats"]["rate_limit_hits"] = client.rate_limit_hits
        self.data["stats"]["bars_saved"] = int(self.data["stats"].get("bars_saved", 0)) + bars_added
        self._flush()

    def mark_failed(self, key: str, err: str, client: TushareHttpClient) -> None:
        self.data.setdefault("failed_keys", {})[key] = f"{datetime.now(timezone.utc).isoformat()} {err[:200]}"
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.data["stats"]["requests"] = client.total_requests
        self.data["stats"]["rate_limit_hits"] = client.rate_limit_hits
        self._flush()

    def set_phase(self, phase: str) -> None:
        self.data["current_phase"] = phase
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


class TushareSyncer:
    """Cache-first Tushare syncer sharing the same `SyncReport` and `MarketDataStore` as `HistorySyncer`."""

    def __init__(
        self,
        *,
        client: TushareHttpClient,
        store: MarketDataStore,
        state_db: StateDatabase,
        macro: MacroDataStore | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.state_db = state_db
        self.macro = macro or MacroDataStore(store.data_dir, market_store=store)

    def _local_date_bounds(
        self,
        symbol: str,
        period: Period,
        session: TradeSessionFilter,
    ) -> tuple[date | None, date | None, int]:
        cov = self.state_db.get_sync_coverage(symbol.upper(), period.value, session.value)
        if not cov or not cov.get("earliest_ts") or not cov.get("latest_ts"):
            return None, None, int(cov.get("bar_count", 0)) if cov else 0
        tz = MARKET_TIMEZONES[Market.from_symbol(symbol)]
        try:
            earliest_d = datetime.fromisoformat(cov["earliest_ts"]).astimezone(tz).date()
            latest_d = datetime.fromisoformat(cov["latest_ts"]).astimezone(tz).date()
            return earliest_d, latest_d, int(cov.get("bar_count", 0))
        except ValueError:
            return None, None, int(cov.get("bar_count", 0))

    def sync_cn_adj_factors(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        close_by_date: dict[str, float] | None = None,
    ) -> int:
        """Sync CN stock (`adj_factor`) or ETF (`fund_adj`) adjustment factors into `corp_actions`.

        Merges newly fetched rows with cached `macro/adj_factor` history before detecting jumps so
        narrow incremental sync windows never miss an ex-date transition across window boundaries.
        """
        sym = symbol.upper().strip()
        ts_code, market = cairn_to_tushare_code(sym)
        if ts_code is None or market != Market.CN:
            return 0
        kind = classify_cn_symbol(sym)
        if kind == "stock":
            api_name = "adj_factor"
            source = "tushare_adj"
            page_hint = 3900
        elif kind == "etf":
            api_name = "fund_adj"
            source = "tushare_fund_adj"
            page_hint = 1900
        else:
            return 0

        adj_rows = self.client.query_date_paginated(
            api_name,
            {"ts_code": ts_code},
            start_date=start_date,
            end_date=end_date,
            page_size_hint=page_hint,
        )
        if adj_rows:
            self.macro.upsert_rows("adj_factor", sym, adj_rows, unique_cols=["ts_code", "trade_date"])

        merged_df = self.macro.read_table("adj_factor", sym)
        all_adj_rows = merged_df.to_dicts() if merged_df is not None and not merged_df.is_empty() else adj_rows
        if len(all_adj_rows) < 2:
            return 0

        closes: dict[str, float] = {}
        cn_tz = MARKET_TIMEZONES[Market.CN]
        for b in self.store.load_bars(sym, Period.DAY, adjust=AdjustMode.NONE):
            closes[b.timestamp.astimezone(cn_tz).strftime("%Y%m%d")] = b.close
        if close_by_date:
            closes.update(close_by_date)

        if kind == "etf":
            # Replace lower-accuracy `tushare_fund_nav` inferences within the covered `fund_adj` span
            # (with a 5-day leading buffer because fund_nav shifts on the conversion date, 1 trading day
            # before the exchange ex-date, which would otherwise cause double adjustment).
            dates8 = sorted(str(r["trade_date"])[:8] for r in all_adj_rows if r.get("trade_date"))
            if dates8:
                min_d = datetime.strptime(dates8[0], "%Y%m%d").date() - timedelta(days=5)
                max_d = datetime.strptime(dates8[-1], "%Y%m%d").date()
                self.state_db.delete_corp_actions_by_source(
                    sym,
                    "tushare_fund_nav",
                    start_date=min_d.isoformat(),
                    end_date=max_d.isoformat(),
                )

        existing_ex = {a.ex_date for a in self.state_db.get_corp_actions(sym)}
        synth = [
            a
            for a in adj_factors_to_corp_actions(sym, all_adj_rows, closes, source=source)
            if a.ex_date not in existing_ex
        ]
        if not synth:
            return 0
        return self.state_db.upsert_corp_actions(synth)

    def sync_symbol(
        self,
        *,
        symbol: str,
        period: Period,
        start_dt: datetime,
        end_dt: datetime | None = None,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        force_refresh: bool = False,
    ) -> SyncReport:
        """Cache-first sync for a single symbol over Tushare (`day` for CN/HK/US, `1m` for CN equities/ETFs)."""
        sym = symbol.upper().strip()
        ts_code, market = cairn_to_tushare_code(sym)
        if ts_code is None:
            raise TushareError(f"Tushare 不支持该指数/标的代码映射: {sym}")

        tz = MARKET_TIMEZONES[market]
        end_utc = datetime.now(timezone.utc) if end_dt is None else (
            end_dt.replace(tzinfo=timezone.utc) if end_dt.tzinfo is None else end_dt.astimezone(timezone.utc)
        )
        start_utc = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt.astimezone(timezone.utc)
        start_d = start_utc.astimezone(tz).date()
        end_d = end_utc.astimezone(tz).date()

        cov_earliest, cov_latest, cached_count = self._local_date_bounds(sym, period, session)
        if not force_refresh and is_window_covered_locally(start_d, end_d, cov_earliest, cov_latest):
            return SyncReport(
                symbol=sym,
                period=period,
                session=session,
                fetched_bars=0,
                total_cached_bars=cached_count,
                api_calls=0,
                cache_hit_only=True,
                new_quota_consumed=False,
                note="本地缓存已覆盖（Tushare 零 API 请求）",
                source="tushare",
            )

        req_before = self.client.total_requests

        if period == Period.DAY:
            start_str = start_d.strftime("%Y%m%d")
            end_str = end_d.strftime("%Y%m%d")
            if market == Market.CN:
                kind = classify_cn_symbol(sym)
                api_name = "index_daily" if kind == "index" else ("fund_daily" if kind == "etf" else "daily")
                rows = self.client.query_date_paginated(
                    api_name,
                    {"ts_code": ts_code},
                    start_date=start_str,
                    end_date=end_str,
                    page_size_hint=3900,
                )
                bars = tushare_daily_to_bars(sym, Market.CN, rows, is_cn_lot_vol=True)
                total_cached = self.store.save_bars(bars, session=session) if bars else cached_count
                if kind in ("stock", "etf"):
                    try:
                        close_by_date = {
                            str(r["trade_date"]): float(r["close"])
                            for r in rows
                            if r.get("trade_date") and r.get("close") is not None
                        }
                        self.sync_cn_adj_factors(
                            symbol=sym,
                            start_date=start_str,
                            end_date=end_str,
                            close_by_date=close_by_date,
                        )
                    except TushareAuthError:
                        raise
                    except Exception:
                        pass
            else:
                api_name = "hk_daily" if market == Market.HK else "us_daily"
                rows = self.client.query_date_paginated(
                    api_name,
                    {"ts_code": ts_code},
                    start_date=start_str,
                    end_date=end_str,
                    page_size_hint=3900,
                )
                bars = tushare_daily_to_bars(sym, market, rows, is_cn_lot_vol=False)
                # Preserve Cairn's NoAdjust invariant: Tushare us_daily/hk_daily are split-adjusted,
                # so un-adjust against known future splits before writing into MarketDataStore.
                existing_splits = [a for a in self.state_db.get_corp_actions(sym) if abs(a.split_ratio - 1.0) > 1e-4]
                if existing_splits:
                    bars = unadjust_bars_with_splits(bars, existing_splits)
                total_cached = self.store.save_bars(bars, session=session) if bars else cached_count

            api_calls = self.client.total_requests - req_before
            return SyncReport(
                symbol=sym,
                period=period,
                session=session,
                fetched_bars=len(bars),
                total_cached_bars=total_cached,
                api_calls=api_calls,
                cache_hit_only=False,
                new_quota_consumed=False,
                note=f"Tushare {api_name} 日线同步完成",
                source="tushare",
            )

        if period == Period.MIN_1:
            if market != Market.CN or classify_cn_symbol(sym) == "index":
                raise TushareError(f"Tushare stk_mins 仅支持 A 股股票/ETF 1m，不支持 {sym}")

            windows: list[tuple[date, date]] = []
            cur = end_d
            while cur >= start_d:
                win_start = max(start_d, cur - timedelta(days=29))
                windows.append((win_start, cur))
                cur = win_start - timedelta(days=1)

            fetched_total = 0
            skipped_windows = 0
            empty_streak = 0
            for w_start, w_end in windows:
                if not force_refresh and is_window_covered_locally(w_start, w_end, cov_earliest, cov_latest):
                    skipped_windows += 1
                    empty_streak = 0
                    continue
                rows = self.client.query(
                    "stk_mins",
                    {
                        "ts_code": ts_code,
                        "freq": "1min",
                        "start_date": f"{w_start.strftime('%Y-%m-%d')} 09:00:00",
                        "end_date": f"{w_end.strftime('%Y-%m-%d')} 15:30:00",
                    },
                )
                bars = tushare_mins_to_bars(sym, rows, period=Period.MIN_1, align_left_endpoint=True)
                if bars:
                    self.store.save_bars(bars, session=session)
                    fetched_total += len(bars)
                    empty_streak = 0
                else:
                    empty_streak += 1
                if empty_streak >= 6:
                    break

            _, _, total_cached = self._local_date_bounds(sym, period, session)
            api_calls = self.client.total_requests - req_before
            return SyncReport(
                symbol=sym,
                period=period,
                session=session,
                fetched_bars=fetched_total,
                total_cached_bars=total_cached,
                api_calls=api_calls,
                cache_hit_only=(api_calls == 0),
                new_quota_consumed=False,
                note=(
                    f"Tushare 1m 同步完成（左端点对齐，跳过 {skipped_windows} 个已缓存窗口）"
                    if skipped_windows
                    else "Tushare 1m 同步完成（左端点对齐）"
                ),
                source="tushare",
            )

        raise TushareError(f"Tushare 暂不支持周期 {period.value}（支持 day 与 CN 1m）")

    def run_archive_phases(
        self,
        *,
        cn_symbols: list[str],
        hk_us_symbols: list[str],
        phases: set[str] | None = None,
        years: int = 8,
        min_years: int = 8,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run resumable multi-phase Tushare archive sync (Phases 1..6) using `tushare_sync_state.json`."""
        log = log_cb or (lambda msg: print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True))
        eff_phases = phases or {"1", "2", "3", "4", "5", "6"}
        state = TushareArchiveState(self.macro.root / "tushare_sync_state.json")
        today_str = date.today().strftime("%Y%m%d")
        start_ny = date(date.today().year - years, 1, 1).strftime("%Y%m%d")
        cn_stocks = [s for s in cn_symbols if classify_cn_symbol(s) == "stock"]
        t0 = time.monotonic()

        # Phase 1: CSI 300 & broad indices + Top 4 CSI 300 ETFs & 4 flagship ETFs (2012~today)
        if "1" in eff_phases:
            state.set_phase("phase1_csi300_etf_ratio")
            log("=== Phase 1: CSI 300 & Broad Indices + Flagship ETFs (2012~today) ===")
            start_str = "20120101"
            for idx_code in EXTRA_BROAD_INDICES:
                k_basic = f"p1:index_dailybasic:{idx_code}"
                if not state.is_done(k_basic):
                    try:
                        rows = self.client.query_date_paginated(
                            "index_dailybasic",
                            {"ts_code": idx_code},
                            start_date=start_str,
                            end_date=today_str,
                            fields="ts_code,trade_date,total_mv,float_mv,total_share,float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb",
                            page_size_hint=2900,
                        )
                        cnt = self.macro.upsert_rows("index_dailybasic", idx_code, rows, unique_cols=["ts_code", "trade_date"])
                        log(f"  index_dailybasic {idx_code}: {cnt} rows cached")
                        state.mark_done(k_basic, self.client)
                    except Exception as exc:
                        log(f"  WARN index_dailybasic {idx_code}: {exc}")
                        state.mark_failed(k_basic, str(exc), self.client)

                k_daily = f"p1:index_daily:{idx_code}"
                if not state.is_done(k_daily):
                    try:
                        rows = self.client.query_date_paginated(
                            "index_daily",
                            {"ts_code": idx_code},
                            start_date=start_str,
                            end_date=today_str,
                            page_size_hint=3900,
                        )
                        bars = tushare_daily_to_bars(idx_code, Market.CN, rows, is_cn_lot_vol=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                        log(f"  index_daily {idx_code}: +{len(bars)} Cairn day bars (unified cache)")
                        state.mark_done(k_daily, self.client, bars_added=len(bars))
                    except Exception as exc:
                        log(f"  WARN index_daily {idx_code}: {exc}")
                        state.mark_failed(k_daily, str(exc), self.client)

            for etf_code in [e["ts_code"] for e in TOP_CSI300_ETFS] + EXTRA_FLAGSHIP_ETFS:
                k_share = f"p1:fund_share:{etf_code}"
                if not state.is_done(k_share):
                    try:
                        rows = self.client.query_date_paginated(
                            "fund_share",
                            {"ts_code": etf_code},
                            start_date=start_str,
                            end_date=today_str,
                            page_size_hint=1900,
                        )
                        cnt = self.macro.upsert_rows("fund_share", etf_code, rows, unique_cols=["ts_code", "trade_date"])
                        log(f"  fund_share {etf_code}: {cnt} rows cached")
                        state.mark_done(k_share, self.client)
                    except Exception as exc:
                        log(f"  WARN fund_share {etf_code}: {exc}")
                        state.mark_failed(k_share, str(exc), self.client)

                k_fd = f"p1:fund_daily:{etf_code}"
                if not state.is_done(k_fd):
                    try:
                        rows = self.client.query_date_paginated(
                            "fund_daily",
                            {"ts_code": etf_code},
                            start_date=start_str,
                            end_date=today_str,
                            page_size_hint=1900,
                        )
                        bars = tushare_daily_to_bars(etf_code, Market.CN, rows, is_cn_lot_vol=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                        log(f"  fund_daily {etf_code}: +{len(bars)} Cairn day bars (unified cache)")
                        state.mark_done(k_fd, self.client, bars_added=len(bars))
                    except Exception as exc:
                        log(f"  WARN fund_daily {etf_code}: {exc}")
                        state.mark_failed(k_fd, str(exc), self.client)

                k_nav = f"p1:fund_nav:{etf_code}"
                if not state.is_done(k_nav):
                    try:
                        rows = self.client.query_date_paginated(
                            "fund_nav",
                            {"ts_code": etf_code},
                            date_field="nav_date",
                            start_date=start_str,
                            end_date=today_str,
                            page_size_hint=1900,
                        )
                        cnt = self.macro.upsert_rows(
                            "fund_nav",
                            etf_code,
                            rows,
                            unique_cols=["ts_code", "nav_date"],
                            sort_col="nav_date",
                        )
                        nav_actions: list[CorpAction] = []
                        if not any(a.source == "tushare_fund_adj" for a in self.state_db.get_corp_actions(etf_code)):
                            close_by_d = self.macro._read_daily_close_map(etf_code, market=Market.CN)
                            nav_actions = fund_nav_to_corp_actions(etf_code, rows, close_by_d)
                            if nav_actions:
                                self.state_db.upsert_corp_actions(nav_actions)
                        log(f"  fund_nav {etf_code}: {cnt} rows cached (+{len(nav_actions)} corp_actions)")
                        state.mark_done(k_nav, self.client)
                    except Exception as exc:
                        log(f"  WARN fund_nav {etf_code}: {exc}")
                        state.mark_failed(k_nav, str(exc), self.client)

        # Phase 2: Macro market flows (moneyflow_hsgt + margin, 2015~today)
        if "2" in eff_phases:
            state.set_phase("phase2_macro_flows")
            log("=== Phase 2: Macro Flows (moneyflow_hsgt + margin, 2015~today) ===")
            start_str = "20150101"
            if not state.is_done("p2:moneyflow_hsgt"):
                try:
                    rows = self.client.query_date_paginated(
                        "moneyflow_hsgt", {}, start_date=start_str, end_date=today_str, page_size_hint=280
                    )
                    cnt = self.macro.upsert_rows("flows", "moneyflow_hsgt", rows, unique_cols=["trade_date"])
                    log(f"  moneyflow_hsgt: {cnt} rows cached")
                    state.mark_done("p2:moneyflow_hsgt", self.client)
                except Exception as exc:
                    log(f"  WARN moneyflow_hsgt: {exc}")
                    state.mark_failed("p2:moneyflow_hsgt", str(exc), self.client)

            # Macro economic tables powering MacroAllWeatherStrategy (cn_m, sf_month, CN10Y)
            if not state.is_done("p2:macro_cn_m"):
                try:
                    rows = self.client.query("cn_m", {"start_m": "201101", "end_m": today_str[:6]})
                    cnt = self.macro.upsert_rows("macro", "CN_M", rows, unique_cols=["month"], sort_col="month")
                    log(f"  macro cn_m: {cnt} rows cached")
                    state.mark_done("p2:macro_cn_m", self.client)
                except Exception as exc:
                    log(f"  WARN macro cn_m: {exc}")
                    state.mark_failed("p2:macro_cn_m", str(exc), self.client)

            if not state.is_done("p2:macro_sf_month"):
                try:
                    rows = self.client.query("sf_month", {"start_m": "201101", "end_m": today_str[:6]})
                    cnt = self.macro.upsert_rows("macro", "SF_MONTH", rows, unique_cols=["month"], sort_col="month")
                    log(f"  macro sf_month: {cnt} rows cached")
                    state.mark_done("p2:macro_sf_month", self.client)
                except Exception as exc:
                    log(f"  WARN macro sf_month: {exc}")
                    state.mark_failed("p2:macro_sf_month", str(exc), self.client)

            if not state.is_done("p2:macro_cn10y"):
                try:
                    rows = self.client.query_date_paginated(
                        "yc_cb",
                        {"ts_code": "1001.CB", "curve_type": "0", "curve_term": 10.0},
                        start_date="20110101",
                        end_date=today_str,
                        fields="trade_date,curve_term,yield",
                        page_size_hint=1900,
                    )
                    cnt = self.macro.upsert_rows("macro", "CN10Y", rows, unique_cols=["trade_date"])
                    log(f"  macro CN10Y: {cnt} rows cached")
                    state.mark_done("p2:macro_cn10y", self.client)
                except Exception as exc:
                    log(f"  WARN macro CN10Y: {exc}")
                    state.mark_failed("p2:macro_cn10y", str(exc), self.client)

            if not state.is_done("p2:macro_cn_cpi"):
                try:
                    rows = self.client.query("cn_cpi", {"start_m": "201101", "end_m": today_str[:6]})
                    cnt = self.macro.upsert_rows("macro", "CN_CPI", rows, unique_cols=["month"], sort_col="month")
                    log(f"  macro cn_cpi: {cnt} rows cached")
                    state.mark_done("p2:macro_cn_cpi", self.client)
                except Exception as exc:
                    log(f"  WARN macro cn_cpi: {exc}")
                    state.mark_failed("p2:macro_cn_cpi", str(exc), self.client)

            if not state.is_done("p2:macro_cn_ppi"):
                try:
                    rows = self.client.query("cn_ppi", {"start_m": "201101", "end_m": today_str[:6]})
                    cnt = self.macro.upsert_rows("macro", "CN_PPI", rows, unique_cols=["month"], sort_col="month")
                    log(f"  macro cn_ppi: {cnt} rows cached")
                    state.mark_done("p2:macro_cn_ppi", self.client)
                except Exception as exc:
                    log(f"  WARN macro cn_ppi: {exc}")
                    state.mark_failed("p2:macro_cn_ppi", str(exc), self.client)

            if not state.is_done("p2:margin"):
                try:
                    rows = self.client.query_date_paginated(
                        "margin", {}, start_date=start_str, end_date=today_str, page_size_hint=3800
                    )
                    cnt = self.macro.upsert_rows("flows", "margin", rows, unique_cols=["trade_date", "exchange_id"])
                    log(f"  margin: {cnt} rows cached")
                    state.mark_done("p2:margin", self.client)
                except Exception as exc:
                    log(f"  WARN margin: {exc}")
                    state.mark_failed("p2:margin", str(exc), self.client)

        # Phase 3: CN Universe Daily Bars + Adj Factor
        if "3" in eff_phases:
            state.set_phase("phase3_cn_daily_8y")
            log(f"=== Phase 3: CN Universe Daily Bars + Adj Factor ({len(cn_symbols)} symbols, {start_ny}~{today_str}) ===")
            for idx, sym in enumerate(cn_symbols, start=1):
                kind = classify_cn_symbol(sym)
                k_day = f"p3:cn_day:{sym}"
                close_by_date: dict[str, float] = {}
                if not state.is_done(k_day):
                    api_name = "index_daily" if kind == "index" else ("fund_daily" if kind == "etf" else "daily")
                    try:
                        rows = self.client.query_date_paginated(
                            api_name, {"ts_code": sym}, start_date=start_ny, end_date=today_str, page_size_hint=3900
                        )
                        for r in rows:
                            if r.get("trade_date") and r.get("close") is not None:
                                close_by_date[str(r["trade_date"])] = float(r["close"])
                        bars = tushare_daily_to_bars(sym, Market.CN, rows, is_cn_lot_vol=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                        if idx % 15 == 0 or idx == len(cn_symbols):
                            log(f"  [CN day {idx}/{len(cn_symbols)}] {sym} ({api_name}): {len(bars)} bars")
                        state.mark_done(k_day, self.client, bars_added=len(bars))
                    except Exception as exc:
                        log(f"  WARN CN day {sym}: {exc}")
                        state.mark_failed(k_day, str(exc), self.client)

                if kind in ("stock", "etf"):
                    k_adj = f"p3:cn_adj:{sym}"
                    if not state.is_done(k_adj):
                        try:
                            self.sync_cn_adj_factors(
                                symbol=sym,
                                start_date=start_ny,
                                end_date=today_str,
                                close_by_date=close_by_date,
                            )
                            state.mark_done(k_adj, self.client)
                        except Exception as exc:
                            log(f"  WARN CN {('fund_adj' if kind == 'etf' else 'adj_factor')} {sym}: {exc}")
                            state.mark_failed(k_adj, str(exc), self.client)

        # Phase 4: HK & US Universe Daily Bars
        if "4" in eff_phases:
            state.set_phase("phase4_hk_us_daily_8y")
            log(f"=== Phase 4: HK & US Universe Daily Bars ({len(hk_us_symbols)} symbols, {start_ny}~{today_str}) ===")
            for idx, sym in enumerate(hk_us_symbols, start=1):
                k = f"p4:hkus_day:{sym}"
                if state.is_done(k):
                    continue
                ts_code, market = cairn_to_tushare_code(sym)
                if ts_code is None:
                    state.mark_done(k, self.client)
                    continue
                api_name = "hk_daily" if market == Market.HK else "us_daily"
                try:
                    rows = self.client.query_date_paginated(
                        api_name, {"ts_code": ts_code}, start_date=start_ny, end_date=today_str, page_size_hint=3900
                    )
                    bars = tushare_daily_to_bars(sym, market, rows, is_cn_lot_vol=False)
                    existing_splits = [
                        a for a in self.state_db.get_corp_actions(sym) if abs(a.split_ratio - 1.0) > 1e-4
                    ]
                    if existing_splits:
                        bars = unadjust_bars_with_splits(bars, existing_splits)
                    if bars:
                        self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                    if idx % 20 == 0 or idx == len(hk_us_symbols):
                        log(f"  [HK/US day {idx}/{len(hk_us_symbols)}] {sym} ({ts_code}): {len(bars)} bars")
                    state.mark_done(k, self.client, bars_added=len(bars))
                except Exception as exc:
                    log(f"  WARN HK/US day {sym}: {exc}")
                    state.mark_failed(k, str(exc), self.client)

        # Phase 5: CN Stocks daily_basic Valuation & MV Factors
        if "5" in eff_phases:
            state.set_phase("phase5_cn_daily_basic_8y")
            log(f"=== Phase 5: CN Stocks daily_basic Factors ({len(cn_stocks)} stocks, {start_ny}~{today_str}) ===")
            for idx, sym in enumerate(cn_stocks, start=1):
                k = f"p5:daily_basic:{sym}"
                if state.is_done(k):
                    continue
                try:
                    rows = self.client.query_date_paginated(
                        "daily_basic", {"ts_code": sym}, start_date=start_ny, end_date=today_str, page_size_hint=3900
                    )
                    cnt = self.macro.upsert_rows("daily_basic", sym, rows, unique_cols=["ts_code", "trade_date"])
                    if idx % 20 == 0 or idx == len(cn_stocks):
                        log(f"  [daily_basic {idx}/{len(cn_stocks)}] {sym}: {cnt} rows")
                    state.mark_done(k, self.client)
                except Exception as exc:
                    log(f"  WARN daily_basic {sym}: {exc}")
                    state.mark_failed(k, str(exc), self.client)

        # Phase 6: CN 1m Archive (8y chunked, left-endpoint aligned, cache-first skip)
        if "6" in eff_phases:
            state.set_phase("phase6_cn_1m_8y")
            etfs = [s for s in cn_symbols if classify_cn_symbol(s) == "etf"]
            stocks = [s for s in cn_symbols if classify_cn_symbol(s) == "stock"]
            ordered = etfs + stocks
            end_d = date.today()
            start_d = date(end_d.year - min_years, end_d.month, 1)
            windows: list[tuple[date, date]] = []
            cur = end_d
            while cur >= start_d:
                win_start = max(start_d, cur - timedelta(days=29))
                windows.append((win_start, cur))
                cur = win_start - timedelta(days=1)

            log(
                f"=== Phase 6: CN 1m Archive ({len(ordered)} symbols x {len(windows)} 30-day chunks, "
                f"{start_d.isoformat()}~{end_d.isoformat()}, cache-first skip enabled) ==="
            )
            for s_idx, sym in enumerate(ordered, start=1):
                sym_done_key = f"p6:1m_done:{sym}"
                if state.is_done(sym_done_key):
                    continue
                cov_earliest, cov_latest, _ = self._local_date_bounds(
                    sym, Period.MIN_1, TradeSessionFilter.INTRADAY
                )
                empty_streak = 0
                sym_total_bars = 0
                skipped_cached = 0
                for w_start, w_end in windows:
                    ck = f"p6:1m:{sym}:{w_start.strftime('%Y%m%d')}_{w_end.strftime('%Y%m%d')}"
                    if state.is_done(ck):
                        continue
                    if is_window_covered_locally(w_start, w_end, cov_earliest, cov_latest):
                        skipped_cached += 1
                        empty_streak = 0
                        state.mark_done(ck, self.client, bars_added=0)
                        continue
                    try:
                        rows = self.client.query(
                            "stk_mins",
                            {
                                "ts_code": sym,
                                "freq": "1min",
                                "start_date": f"{w_start.strftime('%Y-%m-%d')} 09:00:00",
                                "end_date": f"{w_end.strftime('%Y-%m-%d')} 15:30:00",
                            },
                        )
                        bars = tushare_mins_to_bars(sym, rows, period=Period.MIN_1, align_left_endpoint=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                            sym_total_bars += len(bars)
                            empty_streak = 0
                        else:
                            empty_streak += 1
                        state.mark_done(ck, self.client, bars_added=len(bars))
                        if empty_streak >= 6:
                            log(
                                f"  [1m {s_idx}/{len(ordered)}] {sym}: reached data floor before {w_start}, "
                                f"total +{sym_total_bars} bars (skipped {skipped_cached} cached windows)"
                            )
                            break
                    except Exception as exc:
                        log(f"  WARN 1m {sym} {w_start}~{w_end}: {exc}")
                        state.mark_failed(ck, str(exc), self.client)
                        if "权限" in str(exc) or "不存在" in str(exc):
                            break
                log(
                    f"  [1m {s_idx}/{len(ordered)}] {sym} finished "
                    f"(+{sym_total_bars} bars, skipped {skipped_cached} cached windows)"
                )
                state.mark_done(sym_done_key, self.client)

        state.set_phase("completed")
        elapsed = time.monotonic() - t0
        log(
            f"All requested phases completed in {elapsed/60:.1f} min | "
            f"requests={self.client.total_requests} | rate_limit_hits={self.client.rate_limit_hits}"
        )
        return {
            "elapsed_seconds": round(elapsed, 2),
            "requests": self.client.total_requests,
            "rate_limit_hits": self.client.rate_limit_hits,
            "state": state.data,
        }

    def repair_split_cliffs(
        self,
        *,
        symbols: list[str] | None = None,
        markets: tuple[Market, ...] = (Market.US, Market.HK),
        include_dividends: bool = False,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Scan local `MarketDataStore` daily caches for split/splice cliffs and repair them via Tushare.

        Preserves Cairn's `NoAdjust` raw cache invariant by un-adjusting pre-splice Tushare bars
        and persisting exact corporate split `CorpAction` events into `StateDatabase` so BOTH
        `day` and `1m` forward-adjusted queries become completely seamless.
        """
        log = log_cb or (lambda msg: print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True))
        candidates: list[tuple[str, Market]] = []

        if symbols:
            for raw in symbols:
                sym = raw.upper().strip()
                if sym:
                    candidates.append((sym, Market.from_symbol(sym)))
        else:
            for mkt in markets:
                root = self.store.bars_root / mkt.value / Period.DAY.value / TradeSessionFilter.INTRADAY.value
                if not root.exists():
                    continue
                for sym_dir in sorted(root.iterdir()):
                    if not sym_dir.is_dir() or sym_dir.name.startswith("."):
                        continue
                    sym = sym_dir.name.upper()
                    bars = self.store.load_bars(sym, Period.DAY, adjust=AdjustMode.FORWARD)
                    has_jump = False
                    for i in range(1, len(bars)):
                        p0, p1 = bars[i - 1].close, bars[i].close
                        if p0 > 0 and p1 > 0 and (p1 / p0 < 0.65 or p1 / p0 > 1.55):
                            has_jump = True
                            break
                    if has_jump:
                        candidates.append((sym, mkt))

        repaired_reports: list[dict[str, Any]] = []
        skipped: list[str] = []
        errors: dict[str, str] = {}

        log(f"Repair split/splice cliffs: {len(candidates)} candidate symbol(s) to verify against Tushare")
        for idx, (sym, mkt) in enumerate(candidates, start=1):
            ts_code, mapped_mkt = cairn_to_tushare_code(sym)
            if ts_code is None or mapped_mkt not in (Market.US, Market.HK):
                skipped.append(sym)
                continue
            local_raw = self.store.load_bars(sym, Period.DAY, adjust=AdjustMode.NONE)
            if len(local_raw) < 2:
                skipped.append(sym)
                continue
            tz = MARKET_TIMEZONES[mapped_mkt]
            start_str = local_raw[0].timestamp.astimezone(tz).strftime("%Y%m%d")
            end_str = local_raw[-1].timestamp.astimezone(tz).strftime("%Y%m%d")
            api_name = "us_daily" if mapped_mkt == Market.US else "hk_daily"
            try:
                ts_rows = self.client.query_date_paginated(
                    api_name,
                    {"ts_code": ts_code},
                    start_date=start_str,
                    end_date=end_str,
                    page_size_hint=3900,
                )
                ts_adj_rows: list[dict[str, Any]] | None = None
                if include_dividends and mapped_mkt == Market.US:
                    ts_adj_rows = self.client.query_date_paginated(
                        "us_daily_adj",
                        {"ts_code": ts_code},
                        start_date=start_str,
                        end_date=end_str,
                        page_size_hint=3900,
                    )
                repaired_bars, actions, summary = reconcile_split_and_splice_bars(
                    sym, mapped_mkt, local_raw, ts_rows, ts_adj_rows
                )
                if summary["splice_fixes"]:
                    self.store.save_bars(repaired_bars, session=TradeSessionFilter.INTRADAY)
                if actions:
                    self.state_db.upsert_corp_actions(actions)
                if summary["splice_fixes"] or summary["splits"] or summary["dividends"]:
                    repaired_reports.append(summary)
                    log(
                        f"  [{idx}/{len(candidates)}] REPAIRED {sym}: "
                        f"splices={summary['splice_fixes']} splits={summary['splits']} divs={summary['dividends']}"
                    )
                else:
                    log(f"  [{idx}/{len(candidates)}] CLEAN {sym} (real market move, no split/splice)")
            except Exception as exc:
                errors[sym] = str(exc)
                log(f"  [{idx}/{len(candidates)}] ERROR {sym}: {exc}")

        return {
            "checked": len(candidates),
            "repaired_count": len(repaired_reports),
            "repaired": repaired_reports,
            "skipped": skipped,
            "errors": errors,
            "requests": self.client.total_requests,
        }

    def sync_us_research_archive(
        self,
        *,
        scopes: set[str] | None = None,
        stock_symbols: list[str] | None = None,
        start_date: str = "20150101",
        force_refresh: bool = False,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Resumable checkpointed sync for US macro yields, sector/cross-asset ETFs, and US fundamentals.

        Scopes:
        - `macro`: US_TYCR, US_TRYCR, US_TBR, US_TLTR, US_TRLTR
        - `etfs`: `us_daily_adj` for 11 SPDR Sector ETFs + 14 US Cross-Asset ETFs (25 ETFs)
        - `stocks_adj`: `us_daily_adj` for `stock_symbols` (dividend+split adjusted total-return archive)
        - `fina_indicator`: `us_fina_indicator` (69 PIT fields with `notice_date`) for `stock_symbols`
        - `statements`: targeted `US_STATEMENT_ITEMS` (R&D, Gross Profit, Diluted Shares, Assets, Buybacks, SBC, OCF)
        """
        log = log_cb or (lambda msg: print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True))
        eff_scopes = scopes or {"macro", "etfs", "stocks_adj", "fina_indicator"}
        state = TushareArchiveState(self.macro.root / "us_research_sync_state.json")
        today_str = date.today().strftime("%Y%m%d")
        t0 = time.monotonic()

        def _should_skip(key: str) -> bool:
            return (not force_refresh) and state.is_done(key)

        # 1. US Treasury Yield Curves & Short-Term Bills
        if "macro" in eff_scopes:
            state.set_phase("us_macro")
            log("=== US Research Sync [macro]: US_TYCR / US_TRYCR / US_TBR / US_TLTR / US_TRLTR ===")
            macro_specs = [
                ("us_tycr", "US_TYCR"),
                ("us_trycr", "US_TRYCR"),
                ("us_tbr", "US_TBR"),
                ("us_tltr", "US_TLTR"),
                ("us_trltr", "US_TRLTR"),
            ]
            for api_name, table_name in macro_specs:
                key = f"us:macro:{table_name}"
                if _should_skip(key):
                    continue
                try:
                    rows = self.client.query_date_paginated(
                        api_name,
                        {},
                        date_field="date",
                        start_date=start_date,
                        end_date=today_str,
                        page_size_hint=1900,
                    )
                    cnt = self.macro.upsert_rows("macro", table_name, rows, unique_cols=["date"], sort_col="date")
                    log(f"  {table_name} ({api_name}): {cnt} rows cached")
                    state.mark_done(key, self.client)
                except Exception as exc:
                    log(f"  WARN {table_name}: {exc}")
                    state.mark_failed(key, str(exc), self.client)

        # 2. US Sector & Cross-Asset ETFs (us_daily_adj -> dividend + split forward adjusted)
        if "etfs" in eff_scopes:
            state.set_phase("us_etfs")
            etf_pool = list(dict.fromkeys([s for s, _ in US_SECTOR_ETFS + US_CROSS_ASSET_ETFS]))
            log(f"=== US Research Sync [etfs]: {len(etf_pool)} US ETFs (us_daily_adj, {start_date}~{today_str}) ===")
            for idx, sym in enumerate(etf_pool, start=1):
                key = f"us:etf_adj:{sym}"
                if _should_skip(key):
                    continue
                ts_code = sym[:-3] if sym.endswith(".US") else sym
                try:
                    rows = self.client.query_date_paginated(
                        "us_daily_adj",
                        {"ts_code": ts_code},
                        start_date=start_date,
                        end_date=today_str,
                        page_size_hint=5500,
                    )
                    cnt = self.macro.upsert_rows(
                        "us_daily_adj", sym, rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date"
                    )
                    log(f"  [ETF {idx}/{len(etf_pool)}] {sym}: {cnt} rows")
                    state.mark_done(key, self.client)
                except Exception as exc:
                    log(f"  WARN ETF {sym}: {exc}")
                    state.mark_failed(key, str(exc), self.client)

        # Resolve target US stocks (explicit list or discovered from local US/day cache excluding ETFs/indices)
        etf_set = {s.upper() for s, _ in US_SECTOR_ETFS + US_CROSS_ASSET_ETFS}
        if stock_symbols is not None:
            target_stocks = [s.upper().strip() for s in stock_symbols if s.strip()]
        else:
            us_day_root = self.store.bars_root / Market.US.value / Period.DAY.value / TradeSessionFilter.INTRADAY.value
            target_stocks = sorted(
                d.name.upper()
                for d in (us_day_root.iterdir() if us_day_root.exists() else [])
                if d.is_dir() and not d.name.startswith(".") and d.name.upper() not in etf_set
            )

        # 3. US Stocks dividend+split adjusted daily archive (us_daily_adj)
        if "stocks_adj" in eff_scopes and target_stocks:
            state.set_phase("us_stocks_adj")
            log(f"=== US Research Sync [stocks_adj]: {len(target_stocks)} US stocks (us_daily_adj) ===")
            for idx, sym in enumerate(target_stocks, start=1):
                key = f"us:stock_adj:{sym}"
                if _should_skip(key):
                    continue
                ts_code, _ = cairn_to_tushare_code(sym)
                if not ts_code:
                    state.mark_done(key, self.client)
                    continue
                try:
                    rows = self.client.query_date_paginated(
                        "us_daily_adj",
                        {"ts_code": ts_code},
                        start_date=start_date,
                        end_date=today_str,
                        page_size_hint=5500,
                    )
                    cnt = self.macro.upsert_rows(
                        "us_daily_adj", sym, rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date"
                    )
                    if idx % 10 == 0 or idx == len(target_stocks):
                        log(f"  [StockAdj {idx}/{len(target_stocks)}] {sym}: {cnt} rows")
                    state.mark_done(key, self.client)
                except Exception as exc:
                    log(f"  WARN StockAdj {sym}: {exc}")
                    state.mark_failed(key, str(exc), self.client)

        # 4. US Financial Indicators (69 PIT fields with notice_date, 1 API call/stock)
        if "fina_indicator" in eff_scopes and target_stocks:
            state.set_phase("us_fina_indicator")
            log(f"=== US Research Sync [fina_indicator]: {len(target_stocks)} US stocks ===")
            for idx, sym in enumerate(target_stocks, start=1):
                key = f"us:fina:{sym}"
                if _should_skip(key):
                    continue
                ts_code, _ = cairn_to_tushare_code(sym)
                if not ts_code:
                    state.mark_done(key, self.client)
                    continue
                try:
                    rows = self.client.query(
                        "us_fina_indicator",
                        {"ts_code": ts_code, "start_date": start_date, "end_date": today_str},
                    )
                    cnt = self.macro.upsert_rows(
                        "us_fina_indicator",
                        sym,
                        rows,
                        unique_cols=["ts_code", "end_date", "ind_type", "report_type"],
                        sort_col="end_date",
                    )
                    if idx % 10 == 0 or idx == len(target_stocks):
                        log(f"  [FinaInd {idx}/{len(target_stocks)}] {sym}: {cnt} rows")
                    state.mark_done(key, self.client)
                except Exception as exc:
                    log(f"  WARN FinaInd {sym}: {exc}")
                    state.mark_failed(key, str(exc), self.client)

        # 5. US Targeted 3-Statement Items (Buybacks, SBC, R&D, Gross Profit, Diluted Shares, Assets, OCF)
        if "statements" in eff_scopes and target_stocks:
            state.set_phase("us_statements")
            log(f"=== US Research Sync [statements]: {len(target_stocks)} US stocks x targeted items ===")
            for idx, sym in enumerate(target_stocks, start=1):
                sym_key = f"us:stmt_done:{sym}"
                if _should_skip(sym_key):
                    continue
                ts_code, _ = cairn_to_tushare_code(sym)
                if not ts_code:
                    state.mark_done(sym_key, self.client)
                    continue
                collected_rows: list[dict[str, Any]] = []
                had_error = False
                for api_name, items in US_STATEMENT_ITEMS.items():
                    for alias, ind_name in items:
                        item_key = f"us:stmt:{sym}:{alias}"
                        if _should_skip(item_key):
                            continue
                        try:
                            rows = self.client.query(
                                api_name,
                                {
                                    "ts_code": ts_code,
                                    "ind_name": ind_name,
                                    "start_date": start_date,
                                    "end_date": today_str,
                                },
                            )
                            for r in rows:
                                collected_rows.append({**r, "statement_api": api_name, "item_alias": alias})
                            state.mark_done(item_key, self.client)
                        except Exception as exc:
                            had_error = True
                            log(f"  WARN stmt {sym}.{alias}: {exc}")
                            state.mark_failed(item_key, str(exc), self.client)
                if collected_rows:
                    self.macro.upsert_rows(
                        "us_statements",
                        sym,
                        collected_rows,
                        unique_cols=["ts_code", "end_date", "ind_type", "report_type", "item_alias"],
                        sort_col="end_date",
                    )
                if not had_error:
                    state.mark_done(sym_key, self.client)
                if idx % 5 == 0 or idx == len(target_stocks):
                    log(f"  [Statements {idx}/{len(target_stocks)}] {sym}: +{len(collected_rows)} rows")

        state.set_phase("completed")
        elapsed = time.monotonic() - t0
        log(
            f"US Research Sync finished in {elapsed/60:.1f} min | "
            f"requests={self.client.total_requests} | rate_limit_hits={self.client.rate_limit_hits}"
        )
        return {
            "elapsed_seconds": round(elapsed, 2),
            "requests": self.client.total_requests,
            "rate_limit_hits": self.client.rate_limit_hits,
            "state": state.data,
        }

    def sync_macro_incremental(
        self,
        *,
        scopes: set[str] | None = None,
        lookback_days: int = 20,
        include_daily_basic: bool = True,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Incrementally refresh `MacroDataStore` tables without re-pulling multi-year history.

        Scopes:
        - `csi300`: fast refresh for CSI 300 ETF ratio & CN Macro All-Weather (`000300.SH`
          `index_dailybasic` with full `float_mv`, Top-4 CSI 300 ETF `fund_share` + `fund_nav`,
          and monthly `SF_MONTH`).
        - `cn`: full CN daily macro/research refresh (superset of `csi300`, plus broad indices,
          flagship ETFs, flows, CN macro series, SSE/SZSE market info, `sw_daily`, cached
          `daily_basic`, and `TRADE_CAL`).
        - `us`: US Treasury curves (`US_TYCR`/`US_TRYCR`/`US_TBR`/`US_TLTR`/`US_TRLTR`) and
          25 US Sector/Cross-Asset ETFs (`us_daily_adj`).
        """
        log = log_cb or (lambda _msg: None)
        eff_scopes = {s.strip().lower() for s in (scopes or {"cn", "us"}) if s and s.strip()}
        if "cn" in eff_scopes:
            eff_scopes.add("csi300")

        t0 = time.monotonic()
        req_before = self.client.total_requests
        today = date.today()
        lb_days = max(int(lookback_days), 7)
        start_d = today - timedelta(days=lb_days)
        start_str = start_d.strftime("%Y%m%d")
        end_str = today.strftime("%Y%m%d")
        start_month = (today.replace(day=1) - timedelta(days=120)).strftime("%Y%m")
        end_month = today.strftime("%Y%m")

        updated: dict[str, int] = {}
        errors: dict[str, str] = {}
        auth_aborted = False

        def _dir_latest_yyyymmdd(category: str, col: str = "trade_date") -> str | None:
            d = self.macro.root / category
            if not d.is_dir():
                return None
            max_v: str | None = None
            for p in d.glob("*.parquet"):
                df = self.macro.read_table(category, p.stem)
                if df is None or df.is_empty() or col not in df.columns:
                    continue
                v = df[col].cast(pl.String).drop_nulls().max()
                if v and (max_v is None or str(v) > max_v):
                    max_v = str(v)
            return max_v[:8] if max_v and len(max_v) >= 8 else None

        def _recent_weekdays_after(latest_d8: str | None) -> list[str]:
            if latest_d8 and len(latest_d8) == 8 and latest_d8.isdigit():
                try:
                    cur = max(start_d, datetime.strptime(latest_d8, "%Y%m%d").date() + timedelta(days=1))
                except ValueError:
                    cur = start_d
            else:
                cur = start_d
            out: list[str] = []
            while cur <= today:
                if cur.weekday() < 5:
                    out.append(cur.strftime("%Y%m%d"))
                cur += timedelta(days=1)
            return out

        def _upsert_safe(
            key: str,
            fn: Callable[[], int],
        ) -> None:
            nonlocal auth_aborted
            if auth_aborted:
                return
            try:
                cnt = fn()
                updated[key] = cnt
            except TushareAuthError as exc:
                auth_aborted = True
                errors["auth"] = str(exc)
                log(f"  WARN macro_incremental {key} (token失效，终止后续 Tushare 刷新): {exc}")
            except Exception as exc:
                errors[key] = str(exc)
                log(f"  WARN macro_incremental {key}: {exc}")

        # --- 1) CSI 300 & CN Macro/ETF tables ---
        cn_today = datetime.now(MARKET_TIMEZONES[Market.CN]).date()
        cn_target_d = _last_weekday(cn_today if datetime.now(MARKET_TIMEZONES[Market.CN]).hour >= 15 else (cn_today - timedelta(days=1)))
        cn_target_str = cn_target_d.strftime("%Y%m%d")

        def _table_latest_d8(category: str, name: str, col: str = "trade_date", *, require_non_null: str | None = None) -> str | None:
            df = self.macro.read_table(category, name)
            if df is None or df.is_empty() or col not in df.columns:
                return None
            if require_non_null and require_non_null in df.columns:
                df = df.filter(pl.col(require_non_null).is_not_null())
                if df.is_empty():
                    return None
            v = df[col].cast(pl.String).drop_nulls().max()
            return str(v)[:8] if v and len(str(v)) >= 8 else None

        if "csi300" in eff_scopes or "cn" in eff_scopes:
            is_full_cn = "cn" in eff_scopes
            idx_targets = ["000300.SH"]
            if is_full_cn:
                existing_idx = (
                    sorted(p.stem.upper() for p in (self.macro.root / "index_dailybasic").glob("*.parquet"))
                    if (self.macro.root / "index_dailybasic").is_dir()
                    else []
                )
                idx_targets = list(dict.fromkeys(EXTRA_BROAD_INDICES + existing_idx))

            for idx_code in idx_targets:
                latest_fmv = _table_latest_d8("index_dailybasic", idx_code, "trade_date", require_non_null="float_mv")
                if latest_fmv and latest_fmv >= cn_target_str:
                    updated[f"index_dailybasic:{idx_code}"] = 0
                    continue

                def _sync_idx(_code: str = idx_code) -> int:
                    rows = self.client.query_date_paginated(
                        "index_dailybasic",
                        {"ts_code": _code},
                        start_date=start_str,
                        end_date=end_str,
                        fields="ts_code,trade_date,total_mv,float_mv,total_share,float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb",
                        page_size_hint=2900,
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows("index_dailybasic", _code, rows, unique_cols=["ts_code", "trade_date"])
                    return len(rows)

                _upsert_safe(f"index_dailybasic:{idx_code}", _sync_idx)

            etf_targets = [e["ts_code"] for e in TOP_CSI300_ETFS]
            if is_full_cn:
                existing_etfs = sorted(
                    {
                        p.stem.upper()
                        for sub in ("fund_share", "fund_nav")
                        if (self.macro.root / sub).is_dir()
                        for p in (self.macro.root / sub).glob("*.parquet")
                    }
                )
                etf_targets = list(dict.fromkeys(etf_targets + EXTRA_FLAGSHIP_ETFS + existing_etfs))

            # Batch by missing weekday for full CN (1 call/day for all 14+ ETFs instead of 28 per-ETF calls!)
            # Use targeted per-symbol query for narrow `csi300` scope (4 ETFs).
            if is_full_cn and len(etf_targets) > 4:
                etf_set = {c.upper() for c in etf_targets}
                share_min_latest = min(
                    (_table_latest_d8("fund_share", c, "trade_date") or "" for c in etf_targets),
                    default="",
                )
                share_days = _recent_weekdays_after(share_min_latest or None)
                if share_days:
                    def _sync_share_batch(_days: list[str] = share_days, _targets: set[str] = etf_set) -> int:
                        by_code: dict[str, list[dict[str, Any]]] = {}
                        for d8 in _days:
                            rows = self.client.query("fund_share", {"trade_date": d8})
                            for r in rows:
                                tc = str(r.get("ts_code") or "").upper()
                                if tc in _targets:
                                    by_code.setdefault(tc, []).append(r)
                        total_rows = 0
                        for tc, items in by_code.items():
                            self.macro.upsert_rows("fund_share", tc, items, unique_cols=["ts_code", "trade_date"])
                            total_rows += len(items)
                        return total_rows

                    _upsert_safe("fund_share:batch", _sync_share_batch)

                nav_min_latest = min(
                    (_table_latest_d8("fund_nav", c, "nav_date") or "" for c in etf_targets),
                    default="",
                )
                nav_days = _recent_weekdays_after(nav_min_latest or None)
                if nav_days:
                    def _sync_nav_batch(_days: list[str] = nav_days, _targets: set[str] = etf_set) -> int:
                        by_code: dict[str, list[dict[str, Any]]] = {}
                        for d8 in _days:
                            rows = self.client.query("fund_nav", {"nav_date": d8, "market": "E"})
                            if not rows:
                                rows = self.client.query("fund_nav", {"nav_date": d8})
                            for r in rows:
                                tc = str(r.get("ts_code") or "").upper()
                                if tc in _targets:
                                    by_code.setdefault(tc, []).append(r)
                        total_rows = 0
                        for tc, items in by_code.items():
                            self.macro.upsert_rows(
                                "fund_nav", tc, items, unique_cols=["ts_code", "nav_date"], sort_col="nav_date"
                            )
                            total_rows += len(items)
                        return total_rows

                    _upsert_safe("fund_nav:batch", _sync_nav_batch)
            else:
                for etf_code in etf_targets:
                    def _sync_share(_code: str = etf_code) -> int:
                        rows = self.client.query_date_paginated(
                            "fund_share",
                            {"ts_code": _code},
                            start_date=start_str,
                            end_date=end_str,
                            page_size_hint=1900,
                        )
                        if not rows:
                            return 0
                        self.macro.upsert_rows("fund_share", _code, rows, unique_cols=["ts_code", "trade_date"])
                        return len(rows)

                    def _sync_nav(_code: str = etf_code) -> int:
                        rows = self.client.query_date_paginated(
                            "fund_nav",
                            {"ts_code": _code},
                            date_field="nav_date",
                            start_date=start_str,
                            end_date=end_str,
                            page_size_hint=1900,
                        )
                        if not rows:
                            return 0
                        self.macro.upsert_rows(
                            "fund_nav",
                            _code,
                            rows,
                            unique_cols=["ts_code", "nav_date"],
                            sort_col="nav_date",
                        )
                        return len(rows)

                    _upsert_safe(f"fund_share:{etf_code}", _sync_share)
                    _upsert_safe(f"fund_nav:{etf_code}", _sync_nav)

            # Monthly Social Financing (SF_MONTH) — not covered by Eastmoney free refresher
            def _sync_sf() -> int:
                rows = self.client.query("sf_month", {"start_m": start_month, "end_m": end_month})
                if not rows:
                    return 0
                self.macro.upsert_rows("macro", "SF_MONTH", rows, unique_cols=["month"], sort_col="month")
                return len(rows)

            _upsert_safe("macro:SF_MONTH", _sync_sf)

        if "cn" in eff_scopes:
            # Flows: HSGT & Margin
            def _sync_hsgt() -> int:
                rows = self.client.query_date_paginated(
                    "moneyflow_hsgt", {}, start_date=start_str, end_date=end_str, page_size_hint=280
                )
                if not rows:
                    return 0
                self.macro.upsert_rows("flows", "moneyflow_hsgt", rows, unique_cols=["trade_date"])
                return len(rows)

            def _sync_margin() -> int:
                rows = self.client.query_date_paginated(
                    "margin", {}, start_date=start_str, end_date=end_str, page_size_hint=3800
                )
                if not rows:
                    return 0
                self.macro.upsert_rows("flows", "margin", rows, unique_cols=["trade_date", "exchange_id"])
                return len(rows)

            _upsert_safe("flows:moneyflow_hsgt", _sync_hsgt)
            _upsert_safe("flows:margin", _sync_margin)

            # CN Yields, Rates, FX & Monthly Macro
            for term, tbl in ((10.0, "CN10Y"), (2.0, "CN2Y")):
                def _sync_yc(_term: float = term, _tbl: str = tbl) -> int:
                    rows = self.client.query_date_paginated(
                        "yc_cb",
                        {"ts_code": "1001.CB", "curve_type": "0", "curve_term": _term},
                        start_date=start_str,
                        end_date=end_str,
                        fields="trade_date,curve_term,yield",
                        page_size_hint=1900,
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows("macro", _tbl, rows, unique_cols=["trade_date"])
                    return len(rows)

                _upsert_safe(f"macro:{tbl}", _sync_yc)

            for api_name, tbl in (
                ("cn_m", "CN_M"),
                ("cn_cpi", "CN_CPI"),
                ("cn_ppi", "CN_PPI"),
                ("cn_pmi", "CN_PMI"),
            ):
                def _sync_monthly(_api: str = api_name, _tbl: str = tbl) -> int:
                    rows = self.client.query(_api, {"start_m": start_month, "end_m": end_month})
                    if not rows:
                        return 0
                    self.macro.upsert_rows("macro", _tbl, rows, unique_cols=["month"], sort_col="month")
                    return len(rows)

                _upsert_safe(f"macro:{tbl}", _sync_monthly)

            for api_name, tbl in (("shibor", "SHIBOR"), ("hibor", "HIBOR")):
                def _sync_ibor(_api: str = api_name, _tbl: str = tbl) -> int:
                    rows = self.client.query_date_paginated(
                        _api, {}, date_field="date", start_date=start_str, end_date=end_str, page_size_hint=1900
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows("macro", _tbl, rows, unique_cols=["date"], sort_col="date")
                    return len(rows)

                _upsert_safe(f"macro:{tbl}", _sync_ibor)

            def _sync_fx() -> int:
                rows = self.client.query_date_paginated(
                    "fx_daily",
                    {"ts_code": "USDCNH.FXCM"},
                    start_date=start_str,
                    end_date=end_str,
                    page_size_hint=900,
                )
                if not rows:
                    return 0
                self.macro.upsert_rows("macro", "USDCNH", rows, unique_cols=["ts_code", "trade_date"])
                return len(rows)

            _upsert_safe("macro:USDCNH", _sync_fx)

            # Market breadth (SSE & SZSE daily info)
            for api_name, tbl in (("daily_info", "DAILY_INFO_SSE"), ("sz_daily_info", "SZ_DAILY_INFO")):
                def _sync_mkt(_api: str = api_name, _tbl: str = tbl) -> int:
                    rows = self.client.query_date_paginated(
                        _api, {}, start_date=start_str, end_date=end_str, page_size_hint=1900
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows("market", _tbl, rows, unique_cols=["trade_date", "ts_code"])
                    return len(rows)

                _upsert_safe(f"market:{tbl}", _sync_mkt)

            # Shenwan L1 daily (batch by missing weekday -> 1 call/day instead of 31 calls/sector!)
            sw_dir = self.macro.root / "sw_daily"
            if sw_dir.is_dir() and any(sw_dir.glob("*.parquet")):
                sw_cached = {p.stem.upper() for p in sw_dir.glob("*.parquet")}
                sw_days = _recent_weekdays_after(_dir_latest_yyyymmdd("sw_daily"))
                if sw_days:
                    def _sync_sw_batch(_days: list[str] = sw_days, _cached: set[str] = sw_cached) -> int:
                        by_code: dict[str, list[dict[str, Any]]] = {}
                        for d8 in _days:
                            rows = self.client.query("sw_daily", {"trade_date": d8})
                            for r in rows:
                                tc = str(r.get("ts_code") or "").upper()
                                if tc and (not _cached or tc in _cached):
                                    by_code.setdefault(tc, []).append(r)
                        total_rows = 0
                        for tc, items in by_code.items():
                            self.macro.upsert_rows("sw_daily", tc, items, unique_cols=["ts_code", "trade_date"])
                            total_rows += len(items)
                        return total_rows

                    _upsert_safe("sw_daily:batch", _sync_sw_batch)

            # CN stock daily_basic (batch by missing weekday -> 1 call/day instead of 160 calls!)
            db_dir = self.macro.root / "daily_basic"
            if include_daily_basic and db_dir.is_dir() and any(db_dir.glob("*.parquet")):
                db_cached = {p.stem.upper() for p in db_dir.glob("*.parquet")}
                db_days = _recent_weekdays_after(_dir_latest_yyyymmdd("daily_basic"))
                if db_days:
                    def _sync_db_batch(_days: list[str] = db_days, _cached: set[str] = db_cached) -> int:
                        by_code: dict[str, list[dict[str, Any]]] = {}
                        for d8 in _days:
                            rows = self.client.query("daily_basic", {"trade_date": d8})
                            for r in rows:
                                tc = str(r.get("ts_code") or "").upper()
                                if tc and tc in _cached:
                                    by_code.setdefault(tc, []).append(r)
                        total_rows = 0
                        for tc, items in by_code.items():
                            self.macro.upsert_rows("daily_basic", tc, items, unique_cols=["ts_code", "trade_date"])
                            total_rows += len(items)
                        return total_rows

                    _upsert_safe("daily_basic:batch", _sync_db_batch)

            # Extend TRADE_CAL if max date is within 30 days of today
            cal_df = self.macro.read_table("meta", "TRADE_CAL")
            cal_max = (
                str(cal_df["cal_date"].cast(pl.String).drop_nulls().max())
                if cal_df is not None and not cal_df.is_empty() and "cal_date" in cal_df.columns
                else ""
            )
            horizon_min = (today + timedelta(days=30)).strftime("%Y%m%d")
            if not cal_max or cal_max < horizon_min:
                def _sync_trade_cal() -> int:
                    cal_end = (today + timedelta(days=365)).strftime("%Y%m%d")
                    rows = self.client.query(
                        "trade_cal",
                        {"exchange": "SSE", "start_date": start_str, "end_date": cal_end},
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows(
                        "meta", "TRADE_CAL", rows, unique_cols=["exchange", "cal_date"], sort_col="cal_date"
                    )
                    return len(rows)

                _upsert_safe("meta:TRADE_CAL", _sync_trade_cal)

        # --- 2) US Macro Treasury curves & Sector/Cross-Asset ETFs (us_daily_adj) ---
        if "us" in eff_scopes:
            for api_name, table_name in (
                ("us_tycr", "US_TYCR"),
                ("us_trycr", "US_TRYCR"),
                ("us_tbr", "US_TBR"),
                ("us_tltr", "US_TLTR"),
                ("us_trltr", "US_TRLTR"),
            ):
                def _sync_us_curve(_api: str = api_name, _tbl: str = table_name) -> int:
                    rows = self.client.query_date_paginated(
                        _api, {}, date_field="date", start_date=start_str, end_date=end_str, page_size_hint=1900
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows("macro", _tbl, rows, unique_cols=["date"], sort_col="date")
                    return len(rows)

                _upsert_safe(f"macro:{table_name}", _sync_us_curve)

            us_now = datetime.now(MARKET_TIMEZONES[Market.US])
            us_target_d = _last_weekday(us_now.date() if us_now.hour >= 16 else (us_now.date() - timedelta(days=1)))
            us_target_str = us_target_d.strftime("%Y%m%d")
            us_etf_pool = list(dict.fromkeys([s for s, _ in US_SECTOR_ETFS + US_CROSS_ASSET_ETFS]))
            for sym in us_etf_pool:
                latest_etf = _table_latest_d8("us_daily_adj", sym, "trade_date")
                if latest_etf and latest_etf >= us_target_str:
                    updated[f"us_daily_adj:{sym}"] = 0
                    continue
                ts_code = sym[:-3] if sym.endswith(".US") else sym

                def _sync_us_etf(_sym: str = sym, _tc: str = ts_code) -> int:
                    rows = self.client.query_date_paginated(
                        "us_daily_adj",
                        {"ts_code": _tc},
                        start_date=start_str,
                        end_date=end_str,
                        page_size_hint=5500,
                    )
                    if not rows:
                        return 0
                    self.macro.upsert_rows(
                        "us_daily_adj", _sym, rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date"
                    )
                    return len(rows)

                _upsert_safe(f"us_daily_adj:{sym}", _sync_us_etf)

        elapsed = round(time.monotonic() - t0, 2)
        return {
            "scopes": sorted(eff_scopes),
            "lookback_days": lb_days,
            "updated": updated,
            "updated_tables": sum(1 for v in updated.values() if v > 0),
            "rows_upserted": sum(updated.values()),
            "errors": errors,
            "requests": self.client.total_requests - req_before,
            "rate_limit_hits": self.client.rate_limit_hits,
            "elapsed_seconds": elapsed,
        }
