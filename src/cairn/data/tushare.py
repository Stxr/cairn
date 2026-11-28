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

from cairn.core.models import Bar, CorpAction, Market, Period, TradeSessionFilter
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


class TushareError(RuntimeError):
    """Raised when a Tushare HTTP API call fails after retries."""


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
        self.total_requests: int = 0
        self.rate_limit_hits: int = 0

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
                last_err = TushareError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if attempt < self.max_retries:
                    time.sleep(self.rate_limit_backoff_seconds)
                    continue
                raise last_err

            try:
                body = resp.json()
            except Exception as exc:
                raise TushareError(f"Tushare {api_name} 返回非 JSON: {resp.text[:200]}") from exc

            code = body.get("code")
            msg = str(body.get("msg") or "")
            if code in (0, "0", None):
                data = body.get("data") or {}
                cols = data.get("fields") or []
                items = data.get("items") or []
                return [dict(zip(cols, row)) for row in items]

            is_rate_limited = (
                code in (429, "429", 40203, "40203")
                or "过快" in msg
                or "频率" in msg
                or "每分钟" in msg
                or "limit" in msg.lower()
            )
            if is_rate_limited and attempt < self.max_retries:
                self.rate_limit_hits += 1
                last_err = TushareError(f"Tushare {api_name} 限频 (code={code}): {msg}")
                time.sleep(self.rate_limit_backoff_seconds)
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
) -> list[CorpAction]:
    """Synthesize Cairn `CorpAction` events from Tushare `adj_factor` jumps for dynamic forward adjust."""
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
                            source="tushare_adj",
                        )
                    )
                elif ratio > 0:
                    actions.append(
                        CorpAction(
                            symbol=symbol.upper(),
                            ex_date=ex_date_iso,
                            cash_dividend=0.0,
                            split_ratio=round(ratio, 6),
                            source="tushare_adj",
                        )
                    )
        prev_factor = cur_factor
        prev_date = cur_date

    return actions


# ---------------------------------------------------------------------------
# Local Parquet Macro & Factor Store
# ---------------------------------------------------------------------------


def _atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.write_parquet(tmp, compression="zstd")
    os.replace(tmp, path)


class MacroDataStore:
    """Atomic Zstd Parquet archive for Tushare macro, index, ETF share/NAV, and factor tables."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.root = data_dir / "macro"
        self.root.mkdir(parents=True, exist_ok=True)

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
        idx_daily = self.read_table("index_daily", "000300.SH")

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
                "close": None,
            }

        if idx_daily is not None and not idx_daily.is_empty():
            for r in idx_daily.iter_rows(named=True):
                td = str(r.get("trade_date") or "")[:8]
                if td in idx_map and r.get("close") is not None:
                    idx_map[td]["close"] = float(r["close"])

        # For each ETF, build trade_date -> market cap in 亿元 = (fd_share [万份] / 10000) * unit_nav [元]
        # Fallback to fund_daily.close when unit_nav is missing on a given trade_date.
        etf_mv_maps: dict[str, dict[str, float]] = {}
        etf_share_maps: dict[str, dict[str, float]] = {}
        etf_coverage: list[dict[str, Any]] = []

        for meta in target_etfs:
            code = meta["ts_code"]
            share_df = self.read_table("fund_share", code)
            nav_df = self.read_table("fund_nav", code)
            daily_df = self.read_table("fund_daily", code)

            nav_map: dict[str, float] = {}
            if daily_df is not None and not daily_df.is_empty():
                for r in daily_df.iter_rows(named=True):
                    td = str(r.get("trade_date") or "")[:8]
                    if td and r.get("close") is not None:
                        nav_map[td] = float(r["close"])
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
            dates_sorted = sorted(mv_map.keys())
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
                    "latest_mv_yi": round(mv_map[dates_sorted[-1]], 2) if dates_sorted else None,
                    "latest_share_yi": round(sh_map[dates_sorted[-1]], 2) if dates_sorted else None,
                }
            )

        # Forward-fill last known ETF market cap on trading days where one ETF lagged by 1 day,
        # only after that ETF has its first valid observation.
        all_dates = sorted(idx_map.keys())
        start_cmp = start_date.replace("-", "")[:8] if start_date else None
        end_cmp = end_date.replace("-", "")[:8] if end_date else None

        last_known_mv: dict[str, float] = {}
        series: list[dict[str, Any]] = []

        for td in all_dates:
            for meta in target_etfs:
                code = meta["ts_code"]
                if td in etf_mv_maps[code]:
                    last_known_mv[code] = etf_mv_maps[code][td]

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
            daily_df = self.read_table("fund_daily", sym)
            nav_df = self.read_table("fund_nav", sym)
            if daily_df is None or daily_df.is_empty() or nav_df is None or nav_df.is_empty():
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
            for r in daily_df.sort("trade_date").iter_rows(named=True):
                d8 = str(r.get("trade_date") or "")[:8]
                c = r.get("close")
                if len(d8) != 8 or c is None or float(c) <= 0:
                    continue
                if d8 in nav_by_d:
                    last_nav = nav_by_d[d8]
                if last_nav is not None and last_nav > 0:
                    prem = (float(c) - last_nav) / last_nav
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
        """Build dividend-adjusted CN ETF/index daily Bars from local `macro/` archive (0 API calls)."""
        sym = symbol.upper().strip()
        kind = classify_cn_symbol(sym)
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
                # Build chronologically and guard against unit-scale glitches in Tushare fund_nav
                # (e.g. 511010.SH bond ETF switching adj_nav from 100-yuan par to 1-yuan par overnight
                # while raw close price barely moved).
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
                            # Only accept a >3x adjustment factor jump if raw close actually split inversely
                            c_now = close_by_d.get(d8)
                            c_prev = close_by_d.get(prev_d8 or "")
                            px_ratio = (c_now / c_prev) if (c_now and c_prev and c_prev > 0) else 1.0
                            # True split: af_ratio * px_ratio ≈ 1.0 (within [0.7, 1.3]); unit-scale glitch violates this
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


# ---------------------------------------------------------------------------
# Cache-First Tushare Single-Symbol Syncer & Resumable Archive Engine
# ---------------------------------------------------------------------------


def is_window_covered_locally(
    w_start: date,
    w_end: date,
    cov_earliest: date | None,
    cov_latest: date | None,
) -> bool:
    """Return True if `[w_start, w_end]` is already covered by local cache (zero API needed).

    Allows a 3-day trailing tolerance for weekends so a Friday close covers a Saturday/Sunday end date.
    """
    if cov_earliest is None or cov_latest is None:
        return False
    return w_start >= cov_earliest and w_end <= (cov_latest + timedelta(days=3))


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
        self.macro = macro or MacroDataStore(store.data_dir)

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
                if kind == "stock":
                    try:
                        adj_rows = self.client.query_date_paginated(
                            "adj_factor",
                            {"ts_code": ts_code},
                            start_date=start_str,
                            end_date=end_str,
                            page_size_hint=3900,
                        )
                        self.macro.upsert_rows("adj_factor", sym, adj_rows, unique_cols=["ts_code", "trade_date"])
                        close_by_date = {
                            str(r["trade_date"]): float(r["close"])
                            for r in rows
                            if r.get("trade_date") and r.get("close") is not None
                        }
                        existing_ex = {a.ex_date for a in self.state_db.get_corp_actions(sym)}
                        synth = [
                            a
                            for a in adj_factors_to_corp_actions(sym, adj_rows, close_by_date)
                            if a.ex_date not in existing_ex
                        ]
                        if synth:
                            self.state_db.upsert_corp_actions(synth)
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
                        cnt = self.macro.upsert_rows("index_daily", idx_code, rows, unique_cols=["ts_code", "trade_date"])
                        bars = tushare_daily_to_bars(idx_code, Market.CN, rows, is_cn_lot_vol=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                        log(f"  index_daily {idx_code}: {cnt} rows cached (+{len(bars)} Cairn day bars)")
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
                        log(f"  fund_nav {etf_code}: {cnt} rows cached")
                        state.mark_done(k_nav, self.client)
                    except Exception as exc:
                        log(f"  WARN fund_nav {etf_code}: {exc}")
                        state.mark_failed(k_nav, str(exc), self.client)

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
                        cnt = self.macro.upsert_rows("fund_daily", etf_code, rows, unique_cols=["ts_code", "trade_date"])
                        bars = tushare_daily_to_bars(etf_code, Market.CN, rows, is_cn_lot_vol=True)
                        if bars:
                            self.store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                        log(f"  fund_daily {etf_code}: {cnt} rows cached (+{len(bars)} Cairn day bars)")
                        state.mark_done(k_fd, self.client, bars_added=len(bars))
                    except Exception as exc:
                        log(f"  WARN fund_daily {etf_code}: {exc}")
                        state.mark_failed(k_fd, str(exc), self.client)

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

                if kind == "stock":
                    k_adj = f"p3:cn_adj:{sym}"
                    if not state.is_done(k_adj):
                        try:
                            adj_rows = self.client.query_date_paginated(
                                "adj_factor", {"ts_code": sym}, start_date=start_ny, end_date=today_str, page_size_hint=3900
                            )
                            self.macro.upsert_rows("adj_factor", sym, adj_rows, unique_cols=["ts_code", "trade_date"])
                            if not close_by_date:
                                for b in self.store.load_bars(sym, Period.DAY):
                                    close_by_date[b.timestamp.astimezone().strftime("%Y%m%d")] = b.close
                            existing_ex = {a.ex_date for a in self.state_db.get_corp_actions(sym)}
                            synth = [
                                a for a in adj_factors_to_corp_actions(sym, adj_rows, close_by_date)
                                if a.ex_date not in existing_ex
                            ]
                            if synth:
                                self.state_db.upsert_corp_actions(synth)
                            state.mark_done(k_adj, self.client)
                        except Exception as exc:
                            log(f"  WARN CN adj_factor {sym}: {exc}")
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
