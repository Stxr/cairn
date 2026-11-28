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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import polars as pl

from cairn.core.models import Bar, CorpAction, Market, Period
from cairn.data.storage import MARKET_TIMEZONES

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
]

EXTRA_FLAGSHIP_ETFS: list[str] = [
    "510050.SH",  # 上证50ETF
    "510500.SH",  # 中证500ETF
    "512100.SH",  # 中证1000ETF
    "159915.SZ",  # 创业板ETF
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
) -> list[Bar]:
    """Convert Tushare `stk_mins` CN rows to Cairn `Bar` objects (vol in shares, amount in RMB)."""
    tz = ZoneInfo("Asia/Shanghai")
    bars: list[Bar] = []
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
        ts_utc = dt_naive.replace(tzinfo=tz).astimezone(timezone.utc)
        try:
            open_p = float(r["open"])
            high_p = float(r["high"])
            low_p = float(r["low"])
            close_p = float(r["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if close_p <= 0:
            continue
        vol_shares = int(round(float(r.get("vol") or 0.0)))
        turnover = float(r.get("amount") or 0.0)
        bars.append(
            Bar(
                symbol=symbol.upper(),
                market=Market.CN,
                period=period,
                timestamp=ts_utc,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=max(0, vol_shares),
                raw_volume=max(0, int(round(vol_shares / 100.0))),
                turnover=max(0.0, round(turnover, 2)),
                session="normal",
            )
        )
    bars.sort(key=lambda b: b.timestamp)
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
