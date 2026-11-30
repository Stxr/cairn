"""Cache-first incremental historical minute/daily bar syncer with free-quota protection."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

from longbridge.openapi import AdjustType, AsyncQuoteContext, HttpClient, OpenApiException

from cairn.broker.auth import from_lb_candlestick, to_lb_period, to_lb_session
from cairn.core.models import AdjustMode, Bar, CorpAction, Market, Period, SecurityStatic, TradeSessionFilter
from cairn.data.quota import AsyncSlidingWindowLimiter, QuotaBudgetExceededError, StateDatabase, make_history_kline_limiter
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore

FLOOR_DATE_RE = re.compile(r"begin date:(\d{4}-\d{2}-\d{2})")

_AUTHORITATIVE_CORP_SOURCES = frozenset({"tushare_adj", "tushare_fund_adj", "tushare_split_reconcile"})


def _snap_split_ratio(raw_ratio: float) -> float:
    """Snap noisy slope estimates to exact common stock/ETF split ratios when within 1.5%."""
    if raw_ratio <= 0:
        return 1.0
    candidates = [float(n) for n in range(2, 51)] + [1.0 / n for n in range(2, 51)] + [1.2, 1.25, 1.5, 2.5, 3.5]
    for cand in candidates:
        if abs(raw_ratio - cand) / cand <= 0.015:
            return round(cand, 6)
    return round(raw_ratio, 6)


def derive_corp_actions_from_raw_and_fwd(
    symbol: str,
    raw_bars: list[Bar],
    fwd_bars: list[Bar],
    *,
    source: str = "longbridge_fwd_diff",
) -> list[CorpAction]:
    """Derive dividend/split `CorpAction` events by comparing NoAdjust vs ForwardAdjust daily bars.

    Models Longbridge's forward adjustment uniformly across CN (additive dividend + multiplicative split),
    HK (affine mixed), and US (pure multiplicative) via the local affine relation:
        fwd_price = a * raw_price + b
    where `a` is estimated robustly from intraday bar ranges `(fwd_high - fwd_low) / (raw_high - raw_low)`.
    """
    sym = symbol.upper().strip()
    tz = MARKET_TIMEZONES[Market.from_symbol(sym)]
    raw_map = {b.timestamp.astimezone(tz).strftime("%Y-%m-%d"): b for b in raw_bars if b.close > 0}
    fwd_map = {b.timestamp.astimezone(tz).strftime("%Y-%m-%d"): b for b in fwd_bars if b.close > 0}
    dates = sorted(set(raw_map) & set(fwd_map))
    if len(dates) < 2:
        return []

    bar_slopes: list[float | None] = []
    for d in dates:
        rc, fc = raw_map[d], fwd_map[d]
        rr = float(rc.high) - float(rc.low)
        fr = float(fc.high) - float(fc.low)
        bar_slopes.append((fr / rr) if (rr > 1e-6 and fr > 0) else None)

    def _local_slope(idx: int, direction: int) -> float:
        vals: list[float] = []
        rng = range(idx, max(-1, idx - 15), -1) if direction < 0 else range(idx, min(len(dates), idx + 15))
        for k in rng:
            s = bar_slopes[k]
            if s is not None:
                vals.append(s)
                if len(vals) >= 7:
                    break
        if vals:
            return float(median(vals))
        # Fallback to close ratio when all nearby bars are flat limit-up/down bars
        rc, fc = raw_map[dates[idx]], fwd_map[dates[idx]]
        return (fc.close / rc.close) if (rc.close > 0 and fc.close > 0) else 1.0

    actions: list[CorpAction] = []
    a_cur = _local_slope(0, +1)
    r0 = float(raw_map[dates[0]].close)
    f0 = float(fwd_map[dates[0]].close)
    b_cur = f0 - a_cur * r0

    for i in range(1, len(dates)):
        d_prev, d_cur = dates[i - 1], dates[i]
        r_prev, f_prev = float(raw_map[d_prev].close), float(fwd_map[d_prev].close)
        r_cur, f_cur = float(raw_map[d_cur].close), float(fwd_map[d_cur].close)
        if r_prev <= 0 or r_cur <= 0:
            continue

        pred_f = a_cur * r_cur + b_cur
        rel_err = abs(f_cur - pred_f) / max(abs(f_cur), r_cur * a_cur, 1e-6)
        if rel_err <= 1.5e-3:
            # Gently track intercept on ordinary trading days to avoid floating-point drift
            b_cur = f_cur - a_cur * r_cur
            continue

        a_prev = _local_slope(i - 1, -1)
        a_new = _local_slope(i, +1)
        b_new = f_cur - a_new * r_cur

        # Post-ex equivalent price for pre-ex close: f_prev = a_new * r_equiv + b_new
        r_equiv = (f_prev - b_new) / a_new if a_new > 0 else r_prev
        total_factor = (r_equiv / r_prev) if r_prev > 0 else 1.0

        if total_factor > 0 and abs(total_factor - 1.0) > 1e-3:
            slope_ratio = (a_new / a_prev) if a_prev > 0 else 1.0
            if abs(slope_ratio - 1.0) > 0.12:
                split_ratio = _snap_split_ratio(slope_ratio)
                cash_div = max(0.0, round(r_prev - r_equiv * split_ratio, 6))
                if cash_div / r_prev < 1e-3:
                    cash_div = 0.0
            elif total_factor < 1.0:
                split_ratio = 1.0
                cash_div = round(r_prev * (1.0 - total_factor), 6)
            else:
                split_ratio = _snap_split_ratio(1.0 / total_factor)
                cash_div = 0.0

            if cash_div > 0 or (split_ratio > 0 and abs(split_ratio - 1.0) > 1e-4):
                actions.append(
                    CorpAction(
                        symbol=sym,
                        ex_date=d_cur,
                        cash_dividend=cash_div,
                        split_ratio=split_ratio,
                        source=source,
                    )
                )

        a_cur, b_cur = a_new, b_new

    return actions


@dataclass
class SyncReport:
    symbol: str
    period: Period
    session: TradeSessionFilter
    fetched_bars: int
    total_cached_bars: int
    api_calls: int
    cache_hit_only: bool
    new_quota_consumed: bool
    history_floor_date: str | None = None
    note: str = ""
    source: str = "longbridge"


class HistorySyncer:
    """Incrementally backfills historical OHLCV bars into the local Parquet cache.

    Cache-first behavior:
    - Historical raw (`NoAdjust`) bars are immutable once closed.
    - Before hitting Longbridge, checks `StateDatabase.get_sync_coverage()`.
    - Only fetches missing head (older than cached `earliest_ts`) and/or missing tail
      (newer than cached `latest_ts`), saving API calls and respecting the 60 calls / 30s cap.
    - Strictly enforces `QuotaLedger` monthly budget and gracefully stops at the account's
      3-year / 8-year minute candlestick boundary (`301600: begin date:YYYY-MM-DD`).
    """

    def __init__(
        self,
        quote_ctx: AsyncQuoteContext,
        store: MarketDataStore,
        state_db: StateDatabase,
        quota_budget: int = 380,
        limiter: AsyncSlidingWindowLimiter | None = None,
        http_client: HttpClient | None = None,
    ) -> None:
        self.quote_ctx = quote_ctx
        self.store = store
        self.state_db = state_db
        self.quota_budget = quota_budget
        self.limiter = limiter or make_history_kline_limiter()
        self.http_client = http_client

    async def sync_static_info(self, symbols: list[str], chunk_size: int = 200) -> list[SecurityStatic]:
        if not symbols:
            return []
        norm_syms = [s.upper() for s in symbols]
        saved: list[SecurityStatic] = []
        for idx in range(0, len(norm_syms), max(chunk_size, 1)):
            chunk = norm_syms[idx : idx + max(chunk_size, 1)]
            infos = await self.quote_ctx.static_info(chunk)
            for item in infos:
                sym = item.symbol.upper()
                st = SecurityStatic(
                    symbol=sym,
                    market=Market.from_symbol(sym),
                    name_zh=str(getattr(item, "name_cn", "") or getattr(item, "name_zh", "") or ""),
                    name_en=str(getattr(item, "name_en", "") or ""),
                    currency=str(getattr(item, "currency", "HKD") or "HKD"),
                    lot_size=max(int(getattr(item, "lot_size", 1) or 1), 1),
                    exchange=str(getattr(item, "exchange", "") or ""),
                )
                self.state_db.upsert_static(st)
                saved.append(st)
        return saved

    async def sync_corp_actions(
        self,
        symbol: str,
        *,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        max_batches: int = 5,
    ) -> int:
        """Derive dividend/split corporate actions from Longbridge ForwardAdjust vs local NoAdjust day bars.

        Strictly quota-safe: only runs when the symbol already has cached daily bars and is already
        recorded in the current month's quota ledger (never consumes a fresh monthly symbol slot).
        """
        sym = symbol.upper().strip()
        raw_bars = self.store.load_bars(sym, Period.DAY, None, None, session, AdjustMode.NONE)
        if len(raw_bars) < 2:
            return 0
        if not self.state_db.has_queried_symbol_this_month(sym):
            return 0

        earliest_raw = raw_bars[0].timestamp
        cursor: datetime | None = raw_bars[-1].timestamp + timedelta(days=1)
        fwd_bars: list[Bar] = []
        seen_ts: set[datetime] = set()

        try:
            for _ in range(max(max_batches, 1)):
                batch, _floor = await self._fetch_offset_batch(
                    sym,
                    Period.DAY,
                    session,
                    cursor,
                    count=1000,
                    adjust_type=AdjustType.ForwardAdjust,
                )
                if not batch:
                    break
                new_items = [b for b in batch if b.timestamp not in seen_ts]
                if not new_items:
                    break
                for b in new_items:
                    seen_ts.add(b.timestamp)
                fwd_bars.extend(new_items)
                batch_earliest = batch[0].timestamp
                if batch_earliest <= earliest_raw or len(batch) < 1000:
                    break
                cursor = batch_earliest - timedelta(seconds=1)
        except Exception:
            return 0

        if len(fwd_bars) < 2:
            return 0

        derived = derive_corp_actions_from_raw_and_fwd(sym, raw_bars, fwd_bars)
        tz = MARKET_TIMEZONES[Market.from_symbol(sym)]
        cov_start = raw_bars[0].timestamp.astimezone(tz).strftime("%Y-%m-%d")
        cov_end = raw_bars[-1].timestamp.astimezone(tz).strftime("%Y-%m-%d")

        # Cleanly replace prior `longbridge_fwd_diff` rows within this span without touching authoritative sources
        self.state_db.delete_corp_actions_by_source(
            sym,
            "longbridge_fwd_diff",
            start_date=cov_start,
            end_date=cov_end,
        )
        existing_auth = [
            a for a in self.state_db.get_corp_actions(sym) if a.source in _AUTHORITATIVE_CORP_SOURCES
        ]
        auth_dates = [datetime.strptime(a.ex_date, "%Y-%m-%d").date() for a in existing_auth]

        to_save: list[CorpAction] = []
        for act in derived:
            act_d = datetime.strptime(act.ex_date, "%Y-%m-%d").date()
            if any(abs((act_d - ad).days) <= 3 for ad in auth_dates):
                continue
            to_save.append(act)

        if not to_save:
            return 0
        return self.state_db.upsert_corp_actions(to_save)

    async def _fetch_offset_batch(
        self,
        symbol: str,
        period: Period,
        session: TradeSessionFilter,
        end_cursor: datetime | None,
        count: int = 1000,
        adjust_type: AdjustType = AdjustType.NoAdjust,
    ) -> tuple[list[Bar], str | None]:
        """Fetch up to `count` bars backward from `end_cursor` with retry on 301606."""
        lb_period = to_lb_period(period)
        lb_session = to_lb_session(session)
        # Live-verified: Longbridge history_candlesticks_by_offset interprets `time` in EXCHANGE local timezone
        market_tz = MARKET_TIMEZONES[Market.from_symbol(symbol)]
        cursor_arg = (
            end_cursor.astimezone(market_tz).replace(tzinfo=None)
            if end_cursor
            else None
        )

        last_err: Exception | None = None
        for attempt in range(4):
            await self.limiter.acquire(key=symbol)
            try:
                raw = await self.quote_ctx.history_candlesticks_by_offset(
                    symbol,
                    lb_period,
                    adjust_type,
                    False,  # backward in time
                    count,
                    cursor_arg,
                    lb_session,
                )
                bars = [from_lb_candlestick(symbol, period, c) for c in raw]
                bars.sort(key=lambda b: b.timestamp)
                return bars, None
            except OpenApiException as exc:
                code = getattr(exc, "code", None)
                msg = str(getattr(exc, "message", "") or exc)
                # 301600: hit 3yr / 8yr minute candlestick boundary
                m = FLOOR_DATE_RE.search(msg)
                if code == 301600 and m:
                    return [], m.group(1)
                # 301606: transient rate limit -> exponential backoff
                if code == 301606:
                    last_err = exc
                    await asyncio.sleep(1.5 * (2**attempt))
                    continue
                # 301607: monthly symbol quota exceeded -> stop immediately
                if code == 301607:
                    raise QuotaBudgetExceededError(
                        f"Longbridge 服务端返回 301607（当月独立标的查询配额已用完）: {msg}"
                    ) from exc
                raise

        if last_err is not None:
            raise last_err
        return [], None

    async def sync_symbol(
        self,
        symbol: str,
        period: Period,
        start_dt: datetime,
        end_dt: datetime | None = None,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        force_refresh: bool = False,
    ) -> SyncReport:
        """Cache-first incremental sync for a single symbol."""
        sym = symbol.upper()
        start_utc = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        end_utc = (
            now_utc
            if end_dt is None
            else (end_dt.replace(tzinfo=timezone.utc) if end_dt.tzinfo is None else end_dt.astimezone(timezone.utc))
        )

        coverage = self.state_db.get_sync_coverage(sym, period.value, session.value)
        cached_earliest = (
            datetime.fromisoformat(coverage["earliest_ts"]).astimezone(timezone.utc)
            if coverage and coverage.get("earliest_ts")
            else None
        )
        cached_latest = (
            datetime.fromisoformat(coverage["latest_ts"]).astimezone(timezone.utc)
            if coverage and coverage.get("latest_ts")
            else None
        )
        cached_floor = coverage.get("history_floor_date") if coverage else None
        cached_count = int(coverage.get("bar_count", 0)) if coverage else 0

        cached_updated = (
            datetime.fromisoformat(coverage["updated_at"]).astimezone(timezone.utc)
            if coverage and coverage.get("updated_at")
            else None
        )

        # Determine effective target start taking known floor date into account.
        # If the user explicitly requests >30 days earlier than a previously recorded floor
        # and the floor was not freshly confirmed within the last 12 hours (Longbridge tier
        # upgrades from 3yr -> 8yr take effect next trading day), allow a lightweight head probe
        # without re-downloading already-cached bars.
        effective_start = start_utc
        reprobe_floor = False
        if cached_floor and period.is_intraday and not force_refresh:
            floor_dt = datetime.fromisoformat(f"{cached_floor}T00:00:00+00:00")
            floor_confirmed_recently = (
                cached_updated is not None and (now_utc - cached_updated) < timedelta(hours=12)
            )
            if effective_start < floor_dt - timedelta(days=30) and not floor_confirmed_recently:
                reprobe_floor = True
            elif effective_start < floor_dt:
                effective_start = floor_dt
        # Determine missing spans: tail (recent) and head (older history)
        # Allow a 4-day tolerance on historical start for non-trading weekends/holidays
        head_covered = cached_earliest is not None and cached_earliest <= (effective_start + timedelta(days=4))
        # Tail is covered if cached_latest already covers end_utc, OR we synced up to now within last 2 minutes
        tail_covered = (
            (cached_latest is not None and cached_latest >= (end_utc - timedelta(minutes=2)))
            or (
                cached_latest is not None
                and cached_updated is not None
                and end_utc <= cached_updated + timedelta(minutes=2)
            )
        )

        if not force_refresh and head_covered and tail_covered:
            return SyncReport(
                symbol=sym,
                period=period,
                session=session,
                fetched_bars=0,
                total_cached_bars=cached_count,
                api_calls=0,
                cache_hit_only=True,
                new_quota_consumed=False,
                history_floor_date=cached_floor,
                note="本地分钟线缓存已完整命中，零 API 请求",
            )

        # About to call Longbridge history API -> verify & record monthly symbol budget FIRST
        new_slot = self.state_db.record_symbol_query(sym, budget=self.quota_budget)

        collected: list[Bar] = []
        total_fetched = 0
        total_cached = cached_count
        api_calls = 0
        floor_date: str | None = None if (force_refresh or reprobe_floor) else cached_floor
        checkpoint_bars = 20_000

        def _flush_checkpoint(*, final: bool = False) -> None:
            nonlocal total_cached
            if collected:
                total_cached = self.store.save_bars(
                    collected,
                    session=session,
                    history_floor_date=floor_date,
                )
                collected.clear()
            elif final and floor_date and coverage:
                self.state_db.upsert_sync_coverage(
                    symbol=sym,
                    period=period.value,
                    session=session.value,
                    earliest_ts=cached_earliest,
                    latest_ts=cached_latest,
                    bar_count=total_cached,
                    history_floor_date=floor_date,
                )

        async def _pull_backward(stop_at: datetime, start_cursor: datetime | None) -> None:
            nonlocal api_calls, floor_date, total_fetched
            cursor = start_cursor
            prev_earliest: datetime | None = None
            while True:
                batch, hit_floor = await self._fetch_offset_batch(
                    sym, period, session, end_cursor=cursor, count=1000
                )
                api_calls += 1
                if hit_floor:
                    floor_date = hit_floor
                    break
                if not batch:
                    break

                collected.extend(batch)
                total_fetched += len(batch)
                if len(collected) >= checkpoint_bars:
                    _flush_checkpoint()
                earliest_in_batch = batch[0].timestamp
                if earliest_in_batch <= stop_at:
                    break
                if prev_earliest is not None and earliest_in_batch >= prev_earliest:
                    break
                prev_earliest = earliest_in_batch
                cursor = earliest_in_batch - timedelta(seconds=1)
                if len(batch) < 1000:
                    # Fewer than 1,000 bars returned means we reached server earliest data
                    break

        if force_refresh or cached_latest is None or cached_earliest is None:
            # Cold cache (or force_refresh re-probe): pull continuously from end_utc back to effective_start
            start_cursor = None if end_utc >= now_utc - timedelta(minutes=5) else end_utc
            await _pull_backward(stop_at=effective_start, start_cursor=start_cursor)
        else:
            # 1) Missing recent tail: from end_utc back to cached_latest
            if not tail_covered:
                start_cursor = None if end_utc >= now_utc - timedelta(minutes=5) else end_utc
                await _pull_backward(stop_at=cached_latest, start_cursor=start_cursor)
            # 2) Missing older head: from cached_earliest - 1s back to effective_start
            if not head_covered:
                await _pull_backward(
                    stop_at=effective_start,
                    start_cursor=cached_earliest - timedelta(seconds=1),
                )

        _flush_checkpoint(final=True)

        note = f"触达账户历史下限 {floor_date}" if floor_date and floor_date != cached_floor else "增量同步完成"
        return SyncReport(
            symbol=sym,
            period=period,
            session=session,
            fetched_bars=total_fetched,
            total_cached_bars=total_cached,
            api_calls=api_calls,
            cache_hit_only=False,
            new_quota_consumed=new_slot,
            history_floor_date=floor_date,
            note=note,
        )

    async def sync_range(
        self,
        *,
        symbol: str,
        period: Period,
        start_dt: datetime,
        end_dt: datetime,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
    ) -> SyncReport:
        """Fetch an exact historical window `[start_dt, end_dt]` to heal interior cache gaps.

        Unlike `sync_symbol()`, this bypasses head/tail `sync_coverage` shortcuts so missing bars
        sandwiched between `earliest_ts` and `latest_ts` (e.g. after a power outage) are repaired
        with minimal API calls (usually 1 call per trading day).
        """
        sym = symbol.upper()
        s_utc = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt.astimezone(timezone.utc)
        e_utc = end_dt.replace(tzinfo=timezone.utc) if end_dt.tzinfo is None else end_dt.astimezone(timezone.utc)
        if e_utc < s_utc:
            s_utc, e_utc = e_utc, s_utc

        new_slot = self.state_db.record_symbol_query(sym, budget=self.quota_budget)

        # Pad cursor slightly past `e_utc` so inclusive end bar is captured in backward offset pagination
        cursor: datetime | None = e_utc + timedelta(minutes=2)
        collected: list[Bar] = []
        api_calls = 0
        floor_date: str | None = None
        prev_earliest: datetime | None = None
        span_minutes = max(int((e_utc - s_utc).total_seconds() // 60) + 10, 60)
        batch_size = min(max(span_minutes, 120), 1000)

        while True:
            batch, hit_floor = await self._fetch_offset_batch(
                sym, period, session, end_cursor=cursor, count=batch_size
            )
            api_calls += 1
            if hit_floor:
                floor_date = hit_floor
                break
            if not batch:
                break

            in_range = [b for b in batch if s_utc <= b.timestamp <= e_utc]
            collected.extend(in_range)

            earliest_in_batch = batch[0].timestamp
            if earliest_in_batch <= s_utc:
                break
            if prev_earliest is not None and earliest_in_batch >= prev_earliest:
                break
            prev_earliest = earliest_in_batch
            cursor = earliest_in_batch - timedelta(seconds=1)
            if len(batch) < batch_size:
                break

        total_cached = (
            self.store.save_bars(collected, session=session, history_floor_date=floor_date)
            if collected
            else int((self.state_db.get_sync_coverage(sym, period.value, session.value) or {}).get("bar_count", 0))
        )
        return SyncReport(
            symbol=sym,
            period=period,
            session=session,
            fetched_bars=len(collected),
            total_cached_bars=total_cached,
            api_calls=api_calls,
            cache_hit_only=False,
            new_quota_consumed=new_slot,
            history_floor_date=floor_date,
            note=f"区间补洞完成 ({len(collected)} bars)",
        )
