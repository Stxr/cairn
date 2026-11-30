"""Aligned zero-delay CN A-share intraday bar feed (Eastmoney primary + Tencent backup).

Used exclusively as an intraday fallback in QuoteHub for CN symbols where Longbridge
does not push WS Confirmed bars AND returns 15-minute delayed data (non-CN_Connect
stocks and A-share indices).

Alignment invariants verified against Longbridge `NoAdjust` candlesticks:
- Both Eastmoney (`klt=1/5/15/30/60`, `fqt=0`) and Tencent (`m1/m5/m15/m30/m60`)
  timestamp intraday bars by **bar close time** in `Asia/Shanghai`, whereas Cairn /
  Longbridge timestamps bars by **bar open time** in UTC. Subtracting `period`
  aligns timestamps 100% with Longbridge.
- Both feeds report A-share volume in **lots (100 shares/lot)**; normalized to shares
  via `normalize_volume(Market.CN, raw_volume)`.
- Built-in per-provider pacing (random jitter) and circuit breaker prevent triggering
  anti-scraping rate limits.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from cairn.core.models import Bar, Market, Period, normalize_volume

CN_TZ = ZoneInfo("Asia/Shanghai")

EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
TENCENT_MKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

INTRADAY_PERIOD_MINUTES: dict[Period, int] = {
    Period.MIN_1: 1,
    Period.MIN_5: 5,
    Period.MIN_15: 15,
    Period.MIN_30: 30,
    Period.MIN_60: 60,
}

TENCENT_PERIOD_MAP: dict[Period, str] = {
    Period.MIN_1: "m1",
    Period.MIN_5: "m5",
    Period.MIN_15: "m15",
    Period.MIN_30: "m30",
    Period.MIN_60: "m60",
}


def to_eastmoney_secid(symbol: str) -> str:
    """Convert Cairn CN symbol (`600519.SH` / `301588.SZ`) to Eastmoney `secid`."""
    sym = symbol.upper().strip()
    if "." not in sym:
        raise ValueError(f"Invalid CN symbol: {symbol}")
    code, exch = sym.split(".", 1)
    if exch == "SH":
        return f"1.{code}"
    if exch == "SZ":
        return f"0.{code}"
    raise ValueError(f"Unsupported CN exchange in symbol: {symbol}")


def to_tencent_code(symbol: str) -> str:
    """Convert Cairn CN symbol (`600519.SH` / `301588.SZ`) to Tencent code (`sh600519` / `sz301588`)."""
    sym = symbol.upper().strip()
    if "." not in sym:
        raise ValueError(f"Invalid CN symbol: {symbol}")
    code, exch = sym.split(".", 1)
    if exch in ("SH", "SZ"):
        return f"{exch.lower()}{code}"
    raise ValueError(f"Unsupported CN exchange in symbol: {symbol}")


def parse_eastmoney_intraday_rows(
    rows: list[str],
    symbol: str,
    period: Period,
) -> list[Bar]:
    """Parse Eastmoney `f51..f57` (`fqt=0`) intraday rows aligned to Cairn bar-open UTC."""
    minutes = INTRADAY_PERIOD_MINUTES.get(period)
    if minutes is None:
        raise ValueError(f"Eastmoney intraday feed only supports intraday periods, got {period}")

    sym = symbol.upper().strip()
    shift = timedelta(minutes=minutes)
    bars: list[Bar] = []
    for raw in rows:
        parts = raw.split(",")
        if len(parts) < 6:
            continue
        ts_str = parts[0].strip()
        try:
            dt_close = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
            dt_open_utc = (dt_close - shift).astimezone(timezone.utc)
            o = float(parts[1])
            c = float(parts[2])
            h = float(parts[3])
            l = float(parts[4])
            raw_vol = max(0, int(round(float(parts[5]))))
            turnover = max(0.0, float(parts[6])) if len(parts) > 6 and parts[6] else 0.0
        except (ValueError, TypeError):
            continue

        bars.append(
            Bar(
                symbol=sym,
                market=Market.CN,
                period=period,
                timestamp=dt_open_utc,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=normalize_volume(Market.CN, raw_vol),
                raw_volume=raw_vol,
                turnover=turnover,
                session="Intraday",
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def _is_cn_index_symbol(symbol: str) -> bool:
    """Return True for Shanghai (`000xxx.SH`) and Shenzhen (`399xxx.SZ`) index codes."""
    sym = symbol.upper().strip()
    if "." not in sym:
        return False
    code, exch = sym.split(".", 1)
    return (exch == "SH" and code.startswith("000")) or (exch == "SZ" and code.startswith("399"))


def parse_tencent_intraday_rows(
    rows: list[list[Any]],
    symbol: str,
    period: Period,
) -> list[Bar]:
    """Parse Tencent `mkline` rows (`[YYYYMMDDHHMM, O, C, H, L, vol_lots, ...]`) aligned to bar-open UTC."""
    minutes = INTRADAY_PERIOD_MINUTES.get(period)
    if minutes is None:
        raise ValueError(f"Tencent intraday feed only supports intraday periods, got {period}")

    sym = symbol.upper().strip()
    is_index = _is_cn_index_symbol(sym)
    shift = timedelta(minutes=minutes)
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            dt_close = datetime.strptime(str(row[0]).strip()[:12], "%Y%m%d%H%M").replace(tzinfo=CN_TZ)
            dt_open_utc = (dt_close - shift).astimezone(timezone.utc)
            o = float(row[1])
            c = float(row[2])
            h = float(row[3])
            l = float(row[4])
            raw_vol = max(0, int(round(float(row[5]))))
        except (ValueError, TypeError):
            continue

        vol_shares = normalize_volume(Market.CN, raw_vol)
        # Tencent mkline does not expose RMB turnover directly:
        # for stocks/ETFs close * vol_shares is accurate within ~0.3%;
        # for indices `close` is index points (not RMB/share), so leave turnover as 0.0.
        est_turnover = 0.0 if (is_index or vol_shares <= 0) else round(c * vol_shares, 2)
        bars.append(
            Bar(
                symbol=sym,
                market=Market.CN,
                period=period,
                timestamp=dt_open_utc,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=vol_shares,
                raw_volume=raw_vol,
                turnover=est_turnover,
                session="Intraday",
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


@dataclass
class ProviderCircuitState:
    consecutive_failures: int = 0
    open_until_mono: float = 0.0
    last_request_mono: float = 0.0


class CnIntradayFeed:
    """Resilient multi-source CN intraday K-line client (Eastmoney primary + Tencent backup).

    Features:
    - Strict serial per-provider pacing with random jitter (default 1.2s–2.0s)
    - Independent circuit breaker per provider (3 consecutive errors -> 10 min cooldown)
    - Automatic failover from Eastmoney to Tencent before QuoteHub falls back to Longbridge
    """

    PROVIDERS: tuple[str, ...] = ("eastmoney", "tencent")

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 600.0,
        min_interval_range: tuple[float, float] = (1.2, 2.0),
        timeout_seconds: float = 8.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.min_interval_range = min_interval_range
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._states: dict[str, ProviderCircuitState] = {
            p: ProviderCircuitState() for p in self.PROVIDERS
        }
        self._locks: dict[str, asyncio.Lock] = {p: asyncio.Lock() for p in self.PROVIDERS}
        self._rr_cursor: int = 0

    def is_available(self, provider: str, *, mono_now: float | None = None) -> bool:
        now = time.monotonic() if mono_now is None else mono_now
        st = self._states[provider]
        return now >= st.open_until_mono

    def record_success(self, provider: str) -> None:
        st = self._states[provider]
        st.consecutive_failures = 0
        st.open_until_mono = 0.0

    def record_failure(self, provider: str, *, mono_now: float | None = None) -> bool:
        """Record a failure and return True if the circuit breaker just opened."""
        now = time.monotonic() if mono_now is None else mono_now
        st = self._states[provider]
        st.consecutive_failures += 1
        if st.consecutive_failures >= self.failure_threshold:
            st.open_until_mono = now + self.cooldown_seconds
            return True
        return False

    async def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                headers={"User-Agent": DEFAULT_UA},
                timeout=self.timeout_seconds,
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None

    async def _pace(self, provider: str) -> None:
        lo, hi = self.min_interval_range
        if hi <= 0:
            return
        st = self._states[provider]
        now = time.monotonic()
        if st.last_request_mono > 0:
            target_gap = random.uniform(lo, hi) if hi > lo else lo
            wait = target_gap - (now - st.last_request_mono)
            if wait > 0:
                await asyncio.sleep(wait)
        st.last_request_mono = time.monotonic()

    async def _fetch_eastmoney(self, symbol: str, period: Period, limit: int) -> list[Bar]:
        klt = INTRADAY_PERIOD_MINUTES[period]
        client = await self._get_client()
        resp = await client.get(
            EASTMONEY_KLINE_URL,
            params={
                "secid": to_eastmoney_secid(symbol),
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
                "klt": klt,
                "fqt": 0,
                "end": "20500101",
                "lmt": max(1, limit),
            },
        )
        resp.raise_for_status()
        rows = ((resp.json() or {}).get("data") or {}).get("klines") or []
        if not rows:
            raise RuntimeError(f"Eastmoney returned empty klines for {symbol}")
        return parse_eastmoney_intraday_rows(rows, symbol, period)

    async def _fetch_tencent(self, symbol: str, period: Period, limit: int) -> list[Bar]:
        tx_code = to_tencent_code(symbol)
        tx_period = TENCENT_PERIOD_MAP[period]
        client = await self._get_client()
        resp = await client.get(
            TENCENT_MKLINE_URL,
            params={"param": f"{tx_code},{tx_period},,{max(1, limit)}"},
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        rows = (((payload.get("data") or {}).get(tx_code) or {}).get(tx_period)) or []
        if not rows:
            raise RuntimeError(f"Tencent returned empty mkline for {symbol}")
        return parse_tencent_intraday_rows(rows, symbol, period)

    async def fetch_bars(
        self,
        symbol: str,
        period: Period,
        *,
        limit: int = 8,
        rotate_providers: bool = False,
    ) -> tuple[str, list[Bar]]:
        """Fetch aligned intraday bars with automatic failover across providers.

        Returns `(provider_name, bars)` on success, or raises `RuntimeError` if all
        providers are unavailable or failed.
        """
        if period not in INTRADAY_PERIOD_MINUTES:
            raise ValueError(f"Unsupported intraday period: {period}")

        order = list(self.PROVIDERS)
        if rotate_providers and len(order) > 1:
            start = self._rr_cursor % len(order)
            self._rr_cursor += 1
            order = order[start:] + order[:start]

        errors: list[str] = []
        for provider in order:
            if not self.is_available(provider):
                errors.append(f"{provider}: circuit_open")
                continue
            async with self._locks[provider]:
                if not self.is_available(provider):
                    errors.append(f"{provider}: circuit_open")
                    continue
                await self._pace(provider)
                try:
                    if provider == "eastmoney":
                        bars = await self._fetch_eastmoney(symbol, period, limit)
                    else:
                        bars = await self._fetch_tencent(symbol, period, limit)
                    self.record_success(provider)
                    return provider, bars
                except Exception as exc:
                    opened = self.record_failure(provider)
                    suffix = " [circuit opened]" if opened else ""
                    errors.append(f"{provider}: {type(exc).__name__}({exc}){suffix}")

        raise RuntimeError(f"All CN intraday feeds failed for {symbol}: {'; '.join(errors)}")
