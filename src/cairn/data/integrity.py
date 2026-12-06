"""Deterministic 1m/daily market-bar integrity & interior gap detector (zero network).

Detects two classes of missing data that head/tail `sync_coverage` checks miss:
1. `intraday_gap`: Missing minute(s) or power-outage windows inside a trading session
   (e.g., 10:15-11:00 missing while 09:30-10:14 and 13:00-15:00 exist).
2. `missing_day`: Entire confirmed trading days missing compared against peer symbols in
   the same market (naturally holiday-aware without static holiday tables).

Session grids are derived from live Longbridge 1m candlestick conventions:
- CN (`Asia/Shanghai`): `09:30..11:29` + `13:00..15:00` (241 bars)
- HK (`Asia/Hong_Kong`): `09:30..11:59` + `13:00..16:00` (331 bars; half-day `09:30..12:00` = 151 bars)
- US (`America/New_York`): `09:30..15:59` (390 bars; half-day `09:30..12:59` = 210 bars)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from cairn.core.models import (
    Market,
    Period,
    TradeSessionFilter,
    resolve_trading_date,
)
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore


def _minute_range(start_hm: tuple[int, int], end_hm: tuple[int, int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    cur = start_hm[0] * 60 + start_hm[1]
    end = end_hm[0] * 60 + end_hm[1]
    while cur <= end:
        out.append((cur // 60, cur % 60))
        cur += 1
    return out


CN_FULL_MINUTES: tuple[tuple[int, int], ...] = tuple(
    _minute_range((9, 30), (11, 29)) + _minute_range((13, 0), (15, 0))
)
HK_FULL_MINUTES: tuple[tuple[int, int], ...] = tuple(
    _minute_range((9, 30), (11, 59)) + _minute_range((13, 0), (16, 0))
)
HK_HALF_MINUTES: tuple[tuple[int, int], ...] = tuple(_minute_range((9, 30), (12, 0)))
US_FULL_MINUTES: tuple[tuple[int, int], ...] = tuple(_minute_range((9, 30), (15, 59)))
US_HALF_MINUTES: tuple[tuple[int, int], ...] = tuple(_minute_range((9, 30), (12, 59)))

# Market close local time (used to skip still-in-progress trading days during today's scan)
MARKET_CLOSE_LOCAL: dict[Market, time] = {
    Market.CN: time(15, 5),
    Market.HK: time(16, 5),
    Market.US: time(16, 5),
}
# Extended-session close time for `session=all` (US 23/5 post-market closes 20:00 ET before 20:00-21:00 break)
MARKET_CLOSE_LOCAL_EXTENDED: dict[Market, time] = {
    Market.CN: time(15, 5),
    Market.HK: time(16, 5),
    Market.US: time(20, 5),
}


@dataclass(frozen=True)
class BarGap:
    symbol: str
    market: Market
    period: Period
    session: TradeSessionFilter
    trade_date: str  # YYYY-MM-DD in exchange local timezone
    kind: str  # "intraday_gap" | "missing_day"
    start_ts: datetime  # UTC inclusive
    end_ts: datetime  # UTC inclusive
    missing_minutes: int
    start_local: str  # HH:MM
    end_local: str  # HH:MM

    @property
    def gap_key(self) -> str:
        return (
            f"{self.symbol.upper()}|{self.period.value}|{self.session.value}|"
            f"{self.trade_date}|{self.kind}|{self.start_local}-{self.end_local}"
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["market"] = self.market.value
        d["period"] = self.period.value
        d["session"] = self.session.value
        d["start_ts"] = self.start_ts.isoformat()
        d["end_ts"] = self.end_ts.isoformat()
        d["gap_key"] = self.gap_key
        return d


def expected_session_minutes(
    market: Market,
    *,
    peer_max_minute: tuple[int, int] | None = None,
    day_actual_minutes: set[tuple[int, int]] | None = None,
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
) -> tuple[tuple[int, int], ...]:
    """Return canonical expected `(hour, minute)` grid for `market`, handling half-days cleanly.

    For US `session=all` (23/5 trading), overnight/pre/post sessions naturally have sparse zero-trade
    minutes; gap detection therefore enforces continuity strictly on the core RTH window (09:30–15:59 ET)
    while filtering out extended-hours timestamps when inferring half-day early closes.
    """
    if market == Market.CN:
        return CN_FULL_MINUTES
    if market == Market.HK:
        # HK half-day closes at 12:00 (e.g., holiday eve / afternoon typhoon halt)
        if peer_max_minute is not None and peer_max_minute <= (12, 5):
            return HK_HALF_MINUTES
        if peer_max_minute is None and day_actual_minutes:
            max_m = max(day_actual_minutes)
            if (11, 55) <= max_m <= (12, 5) and len(day_actual_minutes) >= 140:
                return HK_HALF_MINUTES
        return HK_FULL_MINUTES
    # US: Black Friday / July 3 / Dec 24 half-days close at 13:00 ET (last 1m bar = 12:59)
    rth_actual = (
        {hm for hm in day_actual_minutes if (9, 30) <= hm <= (16, 0)}
        if (day_actual_minutes and session == TradeSessionFilter.ALL)
        else day_actual_minutes
    )
    if peer_max_minute is not None and peer_max_minute <= (13, 5):
        return US_HALF_MINUTES
    if peer_max_minute is None and rth_actual:
        max_m = max(rth_actual)
        if (12, 55) <= max_m <= (13, 5) and len(rth_actual) >= 200:
            return US_HALF_MINUTES
    return US_FULL_MINUTES


def _local_hm_to_utc(market: Market, d: date, hm: tuple[int, int]) -> datetime:
    tz = MARKET_TIMEZONES[market]
    return datetime(d.year, d.month, d.day, hm[0], hm[1], 0, tzinfo=tz).astimezone(timezone.utc)


def _is_day_closed(
    market: Market,
    d: date,
    now_utc: datetime,
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
) -> bool:
    tz = MARKET_TIMEZONES[market]
    now_local = now_utc.astimezone(tz)
    now_td = (
        resolve_trading_date(now_utc, market)
        if (market == Market.US and session == TradeSessionFilter.ALL)
        else now_local.date()
    )
    if d < now_td:
        return True
    if d > now_td:
        return False
    # If we're in US evening overnight (21:00–23:59 ET), now_local.date() < now_td (next trading day)
    if now_local.date() < d:
        return False
    close_t = (
        MARKET_CLOSE_LOCAL_EXTENDED[market]
        if session == TradeSessionFilter.ALL
        else MARKET_CLOSE_LOCAL[market]
    )
    return now_local.time() >= close_t


def detect_symbol_intraday_gaps(
    *,
    symbol: str,
    market: Market,
    timestamps_utc: list[datetime],
    period: Period = Period.MIN_1,
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
    lookback_days: int = 14,
    now_utc: datetime | None = None,
    peer_trading_days: dict[date, tuple[int, int]] | None = None,
    verified_gap_keys: set[str] | None = None,
) -> list[BarGap]:
    """Detect missing minute spans and missing trading days for a single symbol's 1m cache.

    Args:
        peer_trading_days: Optional `{local_date: max_observed_(hour, minute)}` derived from
            peer symbols in the same market. Enables holiday-safe `missing_day` and half-day detection.
        verified_gap_keys: Gap keys previously verified as legitimately empty upstream (zero trades
            or trading halt) that should be skipped to avoid redundant API calls.
    """
    if period != Period.MIN_1:
        return []

    ref_now = now_utc or datetime.now(timezone.utc)
    tz = MARKET_TIMEZONES[market]
    cutoff_date = (ref_now.astimezone(tz) - timedelta(days=max(1, int(lookback_days)))).date()
    verified = verified_gap_keys or set()

    by_day: dict[date, set[tuple[int, int]]] = {}
    earliest_day: date | None = None
    for ts in timestamps_utc:
        ts_utc = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
        lt = ts_utc.astimezone(tz)
        # Under US 23/5 (`session=all`), Sunday 21:00–23:59 ET belongs to Monday's trading date
        ld = (
            resolve_trading_date(ts_utc, market)
            if (market == Market.US and session == TradeSessionFilter.ALL)
            else lt.date()
        )
        if earliest_day is None or ld < earliest_day:
            earliest_day = ld
        if ld >= cutoff_date:
            hm = (lt.hour, lt.minute)
            # Keep RTH minutes on the trading date (skip overnight evening 21:00-23:59 from RTH minute set)
            if market == Market.US and session == TradeSessionFilter.ALL and lt.date() != ld:
                by_day.setdefault(ld, set())
            else:
                by_day.setdefault(ld, set()).add(hm)

    gaps: list[BarGap] = []
    sym_u = symbol.upper()

    # 1) Intraday minute gaps on days where the symbol has bars
    for d in sorted(by_day.keys()):
        if not _is_day_closed(market, d, ref_now, session=session):
            continue
        actual = by_day[d]
        peer_max = peer_trading_days.get(d) if peer_trading_days else None
        expected = expected_session_minutes(
            market,
            peer_max_minute=peer_max,
            day_actual_minutes=actual,
            session=session,
        )
        # Group contiguous missing indices along the expected session grid
        missing_runs: list[list[tuple[int, int]]] = []
        cur_run: list[tuple[int, int]] = []
        for hm in expected:
            if hm not in actual:
                cur_run.append(hm)
            else:
                if cur_run:
                    missing_runs.append(cur_run)
                    cur_run = []
        if cur_run:
            missing_runs.append(cur_run)

        for run in missing_runs:
            start_hm, end_hm = run[0], run[-1]
            gap = BarGap(
                symbol=sym_u,
                market=market,
                period=period,
                session=session,
                trade_date=d.isoformat(),
                kind="intraday_gap",
                start_ts=_local_hm_to_utc(market, d, start_hm),
                end_ts=_local_hm_to_utc(market, d, end_hm),
                missing_minutes=len(run),
                start_local=f"{start_hm[0]:02d}:{start_hm[1]:02d}",
                end_local=f"{end_hm[0]:02d}:{end_hm[1]:02d}",
            )
            if gap.gap_key not in verified:
                gaps.append(gap)

    # 2) Whole trading days missing (only when peer calendar confirms the market was open)
    if peer_trading_days and earliest_day is not None:
        for d in sorted(peer_trading_days.keys()):
            if d < cutoff_date or d < earliest_day or d in by_day:
                continue
            if not _is_day_closed(market, d, ref_now, session=session):
                continue
            expected = expected_session_minutes(
                market,
                peer_max_minute=peer_trading_days[d],
                session=session,
            )
            start_hm, end_hm = expected[0], expected[-1]
            gap = BarGap(
                symbol=sym_u,
                market=market,
                period=period,
                session=session,
                trade_date=d.isoformat(),
                kind="missing_day",
                start_ts=_local_hm_to_utc(market, d, start_hm),
                end_ts=_local_hm_to_utc(market, d, end_hm),
                missing_minutes=len(expected),
                start_local=f"{start_hm[0]:02d}:{start_hm[1]:02d}",
                end_local=f"{end_hm[0]:02d}:{end_hm[1]:02d}",
            )
            if gap.gap_key not in verified:
                gaps.append(gap)

    gaps.sort(key=lambda g: (g.trade_date, g.start_ts))
    return gaps


def scan_store_1m_gaps(
    store: MarketDataStore,
    symbols: list[tuple[str, Market, TradeSessionFilter]],
    *,
    lookback_days: int = 14,
    now_utc: datetime | None = None,
    verified_gap_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Scan local Parquet 1m cache across `symbols`, using peer consensus for market trading days."""
    ref_now = now_utc or datetime.now(timezone.utc)
    start_dt = ref_now - timedelta(days=max(1, int(lookback_days)) + 2)

    # Pass 1: Load recent 1m timestamps per symbol and build (market, session)-isolated peer calendar
    # Isolating by session ensures US `session=all` (23/5) symbols never pollute `session=intraday`
    # peer calendars with Sunday 21:00 ET timestamps or post-market max minutes.
    ts_by_sym: dict[tuple[str, TradeSessionFilter], list[datetime]] = {}
    market_day_counts: dict[tuple[Market, TradeSessionFilter], dict[date, int]] = {}
    market_day_max_hm: dict[tuple[Market, TradeSessionFilter], dict[date, list[tuple[int, int]]]] = {}
    market_active_syms: dict[tuple[Market, TradeSessionFilter], int] = {}

    for sym, mkt, sess in symbols:
        df = store.load_bars_df(sym, Period.MIN_1, start=start_dt, end=ref_now, session=sess)
        if df.is_empty():
            ts_by_sym[(sym.upper(), sess)] = []
            continue
        ts_list: list[datetime] = df["timestamp"].to_list()
        ts_by_sym[(sym.upper(), sess)] = ts_list
        cal_key = (mkt, sess)
        market_active_syms[cal_key] = market_active_syms.get(cal_key, 0) + 1

        tz = MARKET_TIMEZONES[mkt]
        sym_day_max: dict[date, tuple[int, int]] = {}
        for ts in ts_list:
            lt = ts.astimezone(tz)
            ld = (
                resolve_trading_date(ts, mkt)
                if (mkt == Market.US and sess == TradeSessionFilter.ALL)
                else lt.date()
            )
            hm = (lt.hour, lt.minute)
            # For US `session=all`, track RTH max minute so half-day detection stays accurate
            if mkt == Market.US and sess == TradeSessionFilter.ALL:
                if lt.date() != ld or not ((9, 30) <= hm <= (16, 0)):
                    continue
            prev = sym_day_max.get(ld)
            if prev is None or hm > prev:
                sym_day_max[ld] = hm
        for ld, max_hm in sym_day_max.items():
            dc = market_day_counts.setdefault(cal_key, {})
            dc[ld] = dc.get(ld, 0) + 1
            market_day_max_hm.setdefault(cal_key, {}).setdefault(ld, []).append(max_hm)

    # Build confirmed market trading calendar: day is open if >= threshold peers traded
    peer_calendars: dict[tuple[Market, TradeSessionFilter], dict[date, tuple[int, int]]] = {}
    for cal_key, day_counts in market_day_counts.items():
        n_syms = market_active_syms.get(cal_key, 0)
        threshold = max(1, min(3, n_syms)) if n_syms < 10 else max(3, int(n_syms * 0.25))
        cal: dict[date, tuple[int, int]] = {}
        for ld, cnt in day_counts.items():
            if cnt >= threshold:
                # Use median/75th-percentile max minute across peers to recognize half-days cleanly
                hms = sorted(market_day_max_hm[cal_key][ld])
                cal[ld] = hms[int(len(hms) * 0.75)]
        peer_calendars[cal_key] = cal

    # Pass 2: Detect gaps per symbol
    all_gaps: list[BarGap] = []
    affected_symbols: set[str] = set()
    scanned_with_data = 0

    for sym, mkt, sess in symbols:
        sym_u = sym.upper()
        ts_list = ts_by_sym.get((sym_u, sess), [])
        if not ts_list:
            continue
        scanned_with_data += 1
        sym_gaps = detect_symbol_intraday_gaps(
            symbol=sym_u,
            market=mkt,
            timestamps_utc=ts_list,
            period=Period.MIN_1,
            session=sess,
            lookback_days=lookback_days,
            now_utc=ref_now,
            peer_trading_days=peer_calendars.get((mkt, sess)),
            verified_gap_keys=verified_gap_keys,
        )
        if sym_gaps:
            affected_symbols.add(sym_u)
            all_gaps.extend(sym_gaps)

    return {
        "scanned_symbols": len(symbols),
        "cached_symbols": scanned_with_data,
        "affected_symbols_count": len(affected_symbols),
        "affected_symbols": sorted(affected_symbols),
        "total_gaps": len(all_gaps),
        "total_missing_minutes": sum(g.missing_minutes for g in all_gaps),
        "intraday_gap_count": sum(1 for g in all_gaps if g.kind == "intraday_gap"),
        "missing_day_count": sum(1 for g in all_gaps if g.kind == "missing_day"),
        "lookback_days": lookback_days,
        "gaps": all_gaps,
    }
