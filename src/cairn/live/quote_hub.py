"""Single-WebSocket QuoteHub streaming confirmed 1m bars into local cache, strategies, and notifiers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from longbridge.openapi import AdjustType, AsyncQuoteContext, Config, PushCandlestick
from rich.console import Console

from cairn.broker.auth import from_lb_candlestick, to_lb_period, to_lb_session
from cairn.core.models import (
    Bar,
    ExecutionMode,
    Market,
    Period,
    Position,
    SignalSide,
    TradeSessionFilter,
    is_us_maintenance_window,
)
from cairn.data.cn_intraday_feed import CnIntradayFeed
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OrderManager
from cairn.notify.channel import NotificationKind, NotificationMessage
from cairn.notify.dispatcher import SignalDispatcher
from cairn.strategy.base import BaseStrategy, StrategyContext

MAX_WS_SUBSCRIPTIONS = 500
CN_TZ = ZoneInfo("Asia/Shanghai")
PERIOD_SECONDS: dict[Period, int] = {
    Period.MIN_1: 60,
    Period.MIN_5: 300,
    Period.MIN_15: 900,
    Period.MIN_30: 1800,
    Period.MIN_60: 3600,
}
# Non-CN_Connect symbols receive a 15-minute delayed feed; distinguish them from real-time bars.
CN_DELAY_THRESHOLD_SECONDS = 13 * 60
CN_DELAY_OFFSET_SECONDS = 15 * 60
CN_LB_DELAY_DETECT_SECONDS = 10 * 60
CN_POLL_OFFSET_SECONDS = 5.0
CN_POLL_TAIL_COUNT = 5


def is_cn_intraday_poll_window(now_utc: datetime) -> bool:
    """Return True during CN A-share trading hours plus 15m delayed-feed close buffer."""
    dt = now_utc.astimezone(CN_TZ)
    if dt.weekday() >= 5:
        return False
    hm = dt.hour * 60 + dt.minute
    morning = (9 * 60 + 31) <= hm <= (11 * 60 + 47)
    afternoon = (13 * 60 + 1) <= hm <= (15 * 60 + 17)
    return morning or afternoon


def is_cn_active_session_for_delay_probe(now_utc: datetime) -> bool:
    """Return True strictly inside continuous CN trading hours where 15m LB delay is unambiguous."""
    dt = now_utc.astimezone(CN_TZ)
    if dt.weekday() >= 5:
        return False
    hm = dt.hour * 60 + dt.minute
    morning = (9 * 60 + 36) <= hm <= (11 * 60 + 29)
    afternoon = (13 * 60 + 6) <= hm <= (14 * 60 + 59)
    return morning or afternoon


def is_lb_bars_delayed(bars: list[Bar], period: Period, now_utc: datetime) -> bool:
    """Detect whether Longbridge intraday bars for a CN symbol belong to a 15-min delayed feed."""
    if not bars or not period.is_intraday or not is_cn_active_session_for_delay_probe(now_utc):
        return False
    latest = max(bars, key=lambda b: b.timestamp)
    now_sh = now_utc.astimezone(CN_TZ)
    latest_sh = latest.timestamp.astimezone(CN_TZ)
    if latest_sh.date() != now_sh.date():
        return False
    period_sec = PERIOD_SECONDS.get(period, 60)
    bar_close_utc = latest.timestamp + timedelta(seconds=period_sec)
    return (now_utc - bar_close_utc).total_seconds() >= CN_LB_DELAY_DETECT_SECONDS


def extract_closed_bars(
    bars: list[Bar],
    period: Period,
    now_utc: datetime,
    *,
    grace_seconds: float = 3.0,
) -> list[Bar]:
    """Return only closed (confirmed) bars from an ascending candlestick snapshot.

    Any bar strictly earlier than a newer bar in the same snapshot is guaranteed closed.
    For the trailing bar, check elapsed time against the bar duration (accounting for
    15-minute delayed feeds when the bar timestamp lags wall-clock by >= 13 minutes).
    """
    if not bars:
        return []
    ordered = sorted(bars, key=lambda b: b.timestamp)
    period_sec = PERIOD_SECONDS.get(period)
    if period_sec is None:
        return ordered

    closed = ordered[:-1]
    last = ordered[-1]
    age = (now_utc - last.timestamp).total_seconds()
    if age >= CN_DELAY_THRESHOLD_SECONDS:
        is_last_closed = age >= (CN_DELAY_OFFSET_SECONDS + period_sec + grace_seconds)
    else:
        is_last_closed = age >= (period_sec + grace_seconds)
    if is_last_closed:
        closed.append(last)
    return closed


def _seconds_until_next_poll_tick(
    now_utc: datetime,
    offset_seconds: float = CN_POLL_OFFSET_SECONDS,
) -> float:
    """Sleep duration until `:offset_seconds` past the next minute boundary."""
    sec = now_utc.second + now_utc.microsecond / 1_000_000.0
    wait = (offset_seconds - sec) % 60.0
    if wait < 1.0:
        wait += 60.0
    return wait


class QuoteHub:
    """Maintains the account's sole quote WebSocket, warms indicators from cache, and drives strategies."""

    def __init__(
        self,
        sdk_config: Config,
        store: MarketDataStore,
        dispatcher: SignalDispatcher,
        strategies: list[tuple[BaseStrategy, Period, list[str]]],
        symbol_sessions: dict[str, TradeSessionFilter],
        order_manager: OrderManager | None = None,
        warmup_bars: int = 200,
        console: Console | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cn_poll_fallback: bool = True,
        cn_poll_ws_silence_seconds: float = 90.0,
        cn_poll_pacing_seconds: float = 0.15,
        cn_intraday_feed: CnIntradayFeed | None = None,
        managed_by_db: bool = False,
    ) -> None:
        self.sdk_config = sdk_config
        self.store = store
        self.dispatcher = dispatcher
        self.strategies = strategies
        self.symbol_sessions = {k.upper(): v for k, v in symbol_sessions.items()}
        self.order_manager = order_manager
        self.warmup_bars = warmup_bars
        self.console = console or Console()
        self._on_event = on_event
        self.cn_poll_fallback = cn_poll_fallback
        self._cn_poll_ws_silence_seconds = cn_poll_ws_silence_seconds
        self._cn_poll_pacing_seconds = cn_poll_pacing_seconds
        self._owns_cn_feed = cn_intraday_feed is None
        self._cn_feed = cn_intraday_feed or CnIntradayFeed()
        self._managed_by_db = bool(managed_by_db)

        # Expand history ring buffer automatically when US `session=all` (23h = ~1,380 1m bars/day) is active
        has_us_extended = any(
            sym.endswith(".US") and sess == TradeSessionFilter.ALL
            for sym, sess in self.symbol_sessions.items()
        )
        eff_max_history = max(warmup_bars + 100, 1500 if has_us_extended else 400)
        self.ctx = StrategyContext(max_history=eff_max_history)
        self._quote_ctx: AsyncQuoteContext | None = None
        self._cn_delay_warned: set[str] = set()
        self._cn_lb_delayed: set[str] = set()
        self._last_emitted_ts: dict[tuple[str, Period], datetime] = {}
        self._last_ws_push_at: dict[tuple[str, Period], float] = {}
        self._stop_event = asyncio.Event()
        self.bars_received: int = 0
        self.polled_bars_received: int = 0

    def _emit_event(self, kind: str, message: str, **extra: Any) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "kind": kind,
                    "message": message,
                    **extra,
                }
            )
        except Exception:
            pass

    def _hydrate_strategy_position(self, strategy_name: str, symbol: str, last_price: float = 0.0) -> None:
        """Sync isolated SQLite paper position for (strategy, symbol) into ctx.positions in PAPER mode."""
        if self.order_manager is None or self.order_manager.mode != ExecutionMode.PAPER:
            return
        sym = symbol.upper()
        try:
            rows = self.order_manager.state_db.list_paper_positions(only_open=True)
        except Exception:
            return
        matched = next(
            (r for r in rows if str(r.get("strategy", "")) == strategy_name and str(r.get("symbol", "")).upper() == sym),
            None,
        )
        mkt = Market.from_symbol(sym)
        if matched is not None and int(matched.get("quantity") or 0) > 0:
            qty = int(matched["quantity"])
            avg_cost = float(matched.get("avg_cost") or 0.0)
            px = float(last_price or matched.get("last_price") or avg_cost)
            self.ctx.positions[sym] = Position(
                symbol=sym,
                market=mkt,
                quantity=qty,
                available_quantity=qty,
                avg_cost=avg_cost,
                last_price=px,
            )
        else:
            self.ctx.positions[sym] = Position(
                symbol=sym,
                market=mkt,
                quantity=0,
                available_quantity=0,
                avg_cost=0.0,
                last_price=float(last_price or 0.0),
            )

    def _log_hydrated_paper_positions(self) -> int:
        if self.order_manager is None or self.order_manager.mode != ExecutionMode.PAPER:
            return 0
        managed_strats = {strat.name for strat, _, _ in self.strategies}
        if not managed_strats:
            return 0
        try:
            rows = [
                r
                for r in self.order_manager.state_db.list_paper_positions(only_open=True)
                if str(r.get("strategy", "")) in managed_strats
            ]
        except Exception:
            return 0
        for r in rows:
            sym = str(r["symbol"]).upper()
            qty = int(r["quantity"])
            avg_cost = float(r.get("avg_cost") or 0.0)
            self.ctx.positions[sym] = Position(
                symbol=sym,
                market=Market.from_symbol(sym),
                quantity=qty,
                available_quantity=qty,
                avg_cost=avg_cost,
                last_price=float(r.get("last_price") or avg_cost),
            )
            self.console.print(
                f"  [cyan]↻[/cyan] 已从模拟影子账本恢复持仓：[bold]{r['strategy']}[/bold] "
                f"{sym} x{qty} (均价 {avg_cost:.4f})"
            )
        return len(rows)

    def _collect_subscriptions(self) -> list[tuple[str, Period, TradeSessionFilter]]:
        pairs: dict[tuple[str, Period], TradeSessionFilter] = {}
        for _, period, syms in self.strategies:
            for s in syms:
                sym = s.upper()
                sess = self.symbol_sessions.get(sym, TradeSessionFilter.INTRADAY)
                pairs[(sym, period)] = sess
        unique_syms = {sym for sym, _ in pairs}
        if len(unique_syms) > MAX_WS_SUBSCRIPTIONS:
            raise ValueError(
                f"订阅标的数 ({len(unique_syms)}) 超过长桥单账号上限 {MAX_WS_SUBSCRIPTIONS}"
            )
        return [(sym, period, sess) for (sym, period), sess in pairs.items()]

    async def _warmup_symbol(
        self,
        quote_ctx: AsyncQuoteContext,
        symbol: str,
        period: Period,
        session: TradeSessionFilter,
    ) -> int:
        sym = symbol.upper()
        # 1) Load recent cached bars from local Parquet
        cached = self.store.load_bars(sym, period, session=session)
        tail_cached = cached[-self.warmup_bars :] if cached else []
        for b in tail_cached:
            self.ctx.push_bar(b)
        if tail_cached:
            self._last_emitted_ts[(sym, period)] = tail_cached[-1].timestamp

        # 2) Top up any gap from latest `candlesticks` pull (no history 60/30s slow cap)
        now = datetime.now(timezone.utc)
        try:
            raw = await quote_ctx.candlesticks(
                sym,
                to_lb_period(period),
                min(self.warmup_bars, 1000),
                AdjustType.NoAdjust,
                to_lb_session(session),
            )
            fresh_raw = [from_lb_candlestick(sym, period, c) for c in raw]
            fresh = (
                extract_closed_bars(fresh_raw, period, now)
                if period.is_intraday
                else sorted(fresh_raw, key=lambda b: b.timestamp)
            )

            # Auto-detect 15-min delayed CN symbols (non-CN_Connect / indices) and top up gap
            if (
                self.cn_poll_fallback
                and Market.from_symbol(sym) == Market.CN
                and period.is_intraday
                and is_lb_bars_delayed(fresh_raw, period, now)
            ):
                self._cn_lb_delayed.add(sym)
                self.console.print(
                    f"  [yellow]↻[/yellow] 检测到 [bold]{sym}[/bold] 长桥为 15 分钟延时行情，"
                    f"盘中自动切换东财/腾讯 0 延迟双源对齐落库"
                )
                try:
                    provider, rt_raw = await self._cn_feed.fetch_bars(sym, period, limit=30)
                    rt_closed = extract_closed_bars(rt_raw, period, now)
                    if rt_closed:
                        merged = {b.timestamp: b for b in fresh}
                        for b in rt_closed:
                            merged[b.timestamp] = b
                        fresh = sorted(merged.values(), key=lambda b: b.timestamp)
                        self.console.print(
                            f"    [dim]已通过 {provider} 补齐 {sym} 最近 {len(rt_closed)} 根 0 延迟 K 线[/dim]"
                        )
                except Exception as exc:
                    self.console.print(f"[yellow]预热补拉 {sym} 0 延迟行情失败（沿用长桥）: {exc}[/yellow]")

            if fresh:
                self.store.save_bars(fresh, session=session)
                for b in fresh[-self.warmup_bars :]:
                    self.ctx.push_bar(b)
                prev_ts = self._last_emitted_ts.get((sym, period))
                if prev_ts is None or fresh[-1].timestamp > prev_ts:
                    self._last_emitted_ts[(sym, period)] = fresh[-1].timestamp
                return len(fresh)
        except Exception as exc:
            self.console.print(f"[yellow]预热拉取 {sym} 最新 K 线失败（将沿用本地缓存）: {exc}[/yellow]")
        return len(tail_cached)

    def _resolve_strategy_policy(self, strategy_name: str) -> tuple[bool, list[str] | None, bool, str]:
        """Return `(enabled, target_channels, buy_only, strategy_type)` from SQLite when managed by DB.

        Defense-in-depth gate so a strategy disabled or deleted in `monitor_strategies`
        can never evaluate bars or push notifications even before a reload finishes.
        """
        if not self._managed_by_db or self.dispatcher.state_db is None:
            return True, None, False, ""
        try:
            row = self.dispatcher.state_db.get_monitor_strategy(strategy_name)
        except Exception:
            return True, None, False, ""
        if row is None or not row.get("enabled"):
            return False, None, False, ""
        raw_channels = row.get("channels") or []
        target_channels = [str(c).strip().lower() for c in raw_channels if str(c).strip()] or None
        buy_only = bool(row.get("buy_only", False))
        strat_type = str(row.get("type") or "").strip().lower()
        return True, target_channels, buy_only, strat_type

    async def _process_confirmed_bar(
        self,
        bar: Bar,
        period: Period,
        *,
        source: str = "ws",
    ) -> bool:
        if self._stop_event.is_set():
            return False
        sym = bar.symbol.upper()
        key = (sym, period)
        if source == "ws":
            self._last_ws_push_at[key] = time.monotonic()

        # Deduplicate across WS push & fallback poller (atomic before first await)
        last_ts = self._last_emitted_ts.get(key)
        if last_ts is not None and bar.timestamp <= last_ts:
            return False
        self._last_emitted_ts[key] = bar.timestamp

        self.bars_received += 1
        if source.startswith("poll"):
            self.polled_bars_received += 1

        # Detect CN 15-min delay (overseas node or non-CN_Connect stock) on first confirmed bar
        if bar.market == Market.CN and sym not in self._cn_delay_warned:
            bar_close_ts = bar.timestamp + timedelta(seconds=PERIOD_SECONDS.get(period, 60))
            lag_sec = (datetime.now(timezone.utc) - bar_close_ts).total_seconds()
            if lag_sec > 180:
                self._cn_delay_warned.add(sym)
                warn_msg = (
                    f"A 股延迟告警：{sym} 推送延迟约 {lag_sec / 60:.1f} 分钟。"
                    f"若在国内网络请确认节点为 cn；若已是 cn 节点，说明该标的暂不在中华通（CN_Connect）实时范围。"
                )
                self.console.print(f"[bold yellow]⚠ {warn_msg}[/bold yellow]")
                self._emit_event("warning", warn_msg, symbol=sym, lag_minutes=round(lag_sec / 60, 1))

        # Persist confirmed live bar into local deterministic Parquet cache
        sess = self.symbol_sessions.get(sym, TradeSessionFilter.INTRADAY)
        self.store.save_bars([bar], session=sess)
        self.ctx.push_bar(bar)

        src_tag = f" [dim]\\[{source}][/dim]" if source != "ws" else ""
        self.console.print(
            f"[dim]{bar.timestamp.strftime('%H:%M:%S UTC')}[/dim] "
            f"[cyan]{sym}[/cyan] ({period.value}){src_tag} "
            f"O={bar.open:.3f} H={bar.high:.3f} L={bar.low:.3f} C=[bold]{bar.close:.3f}[/bold] "
            f"V={bar.volume:,}"
        )
        self._emit_event(
            "bar",
            f"{sym} ({period.value}) 收盘定型 C={bar.close:.3f} V={bar.volume:,}",
            symbol=sym,
            period=period.value,
            close=bar.close,
            volume=bar.volume,
            source=source,
        )

        # Evaluate matching strategies (respecting DB enabled/channel/buy_only state & session filter)
        for strat, strat_period, syms in self.strategies:
            if self._stop_event.is_set():
                break
            if strat_period != period or sym not in [s.upper() for s in syms]:
                continue
            enabled, target_channels, buy_only, strat_type = self._resolve_strategy_policy(strat.name)
            if not enabled:
                continue
            if not strat.accepts_bar_session(bar):
                continue
            self._hydrate_strategy_position(strat.name, sym, last_price=bar.close)
            signals = strat.on_bar(bar, self.ctx)
            for sig in signals:
                should_notify = not (buy_only and sig.side != SignalSide.BUY)
                if should_notify:
                    msg_meta: dict[str, Any] = {"strategy_instance": strat.name}
                    if strat_type:
                        msg_meta["strategy_type"] = strat_type
                    await self.dispatcher.dispatch_message(
                        NotificationMessage.from_signal(
                            sig,
                            kind=NotificationKind.SIGNAL,
                            target_channels=target_channels,
                            metadata=msg_meta,
                        )
                    )
                    strat_label = sig.strategy_display_name or sig.strategy
                    self._emit_event(
                        "signal",
                        f"{sig.side.value} {sig.symbol} @ {sig.price:.3f} ({strat_label}): {sig.reason}",
                        symbol=sig.symbol,
                        side=sig.side.value,
                        strategy=sig.strategy,
                        strategy_display_name=strat_label,
                    )
                if (
                    self.order_manager is not None
                    and self.order_manager.mode != ExecutionMode.SIGNAL_ONLY
                ):
                    try:
                        order_res = await self.order_manager.submit_signal(sig)
                        self._hydrate_strategy_position(strat.name, sym, last_price=bar.close)
                        status_s = str(order_res.get("status", "UNKNOWN"))
                        oid = order_res.get("order_id") or ""
                        oqty = order_res.get("quantity") or 0
                        msg_s = (
                            f"[{self.order_manager.mode.value.upper()}] {sig.side.value} {sig.symbol} "
                            f"x{oqty} -> {status_s}"
                            + (f" (order_id={oid})" if oid else f" ({order_res.get('reason', '')})")
                        )
                        self.console.print(f"[cyan]{msg_s}[/cyan]")
                        self._emit_event(
                            "order",
                            msg_s,
                            symbol=sig.symbol,
                            side=sig.side.value,
                            strategy=sig.strategy,
                            status=status_s,
                            order_id=oid,
                        )
                        if self.order_manager.mode != ExecutionMode.PAPER:
                            sym_u = sig.symbol.upper()
                            if order_res.get("accepted"):
                                pos_obj = self.ctx.positions.get(sym_u)
                                if sig.side == SignalSide.BUY:
                                    prev_q = pos_obj.quantity if pos_obj else 0
                                    new_q = prev_q + int(oqty)
                                    self.ctx.positions[sym_u] = Position(
                                        symbol=sym_u,
                                        market=sig.market,
                                        quantity=new_q,
                                        available_quantity=new_q,
                                        avg_cost=float(sig.price),
                                    )
                                else:
                                    prev_q = pos_obj.quantity if pos_obj else 0
                                    rem_q = max(0, prev_q - int(oqty))
                                    self.ctx.positions[sym_u] = Position(
                                        symbol=sym_u,
                                        market=sig.market,
                                        quantity=rem_q,
                                        available_quantity=rem_q,
                                        avg_cost=pos_obj.avg_cost if pos_obj else 0.0,
                                    )
                            elif (
                                sig.side == SignalSide.SELL
                                and status_s == "NO_AVAILABLE_QTY"
                                and order_res.get("broker_total_qty") == 0
                            ):
                                self.ctx.positions[sym_u] = Position(
                                    symbol=sym_u,
                                    market=sig.market,
                                    quantity=0,
                                    available_quantity=0,
                                    avg_cost=0.0,
                                    last_price=float(bar.close),
                                )
                    except Exception as exc:
                        err_msg = f"自动委托失败 ({sig.symbol} {sig.side.value}): {exc}"
                        self.console.print(f"[bold red]{err_msg}[/bold red]")
                        self._emit_event("warning", err_msg, symbol=sig.symbol, strategy=sig.strategy)
        return True

    async def _handle_candlestick_push(self, symbol: str, event: PushCandlestick) -> None:
        # Ignore trailing WS callbacks after stop() or unconfirmed mid-minute ticks
        if self._stop_event.is_set() or not getattr(event, "is_confirmed", True):
            return

        sym = symbol.upper()
        # Map pushed period back to Cairn Period
        matched_period = Period.MIN_1
        for _, p, syms in self.strategies:
            if sym in [s.upper() for s in syms]:
                matched_period = p
                break

        bar: Bar = from_lb_candlestick(sym, matched_period, event.candlestick)
        await self._process_confirmed_bar(bar, matched_period, source="ws")

    async def _fetch_cn_poll_bars(
        self,
        quote_ctx: AsyncQuoteContext,
        sym: str,
        period: Period,
        sess: TradeSessionFilter,
        now_utc: datetime,
    ) -> tuple[str, list[Bar]]:
        """Smart-route CN intraday poll: LB for real-time CN_Connect; EM/TX failover for delayed symbols."""
        rotate_public = len(self._cn_lb_delayed) >= 2

        if sym in self._cn_lb_delayed:
            try:
                provider, bars = await self._cn_feed.fetch_bars(
                    sym,
                    period,
                    limit=CN_POLL_TAIL_COUNT,
                    rotate_providers=rotate_public,
                )
                return f"poll:{provider}", bars
            except Exception as exc:
                self.console.print(
                    f"[yellow]A 股双源补拉 {sym} 失败（自动降级回长桥）: {exc}[/yellow]"
                )
                raw = await quote_ctx.candlesticks(
                    sym,
                    to_lb_period(period),
                    CN_POLL_TAIL_COUNT,
                    AdjustType.NoAdjust,
                    to_lb_session(sess),
                )
                return "poll:lb", [from_lb_candlestick(sym, period, c) for c in raw]

        raw = await quote_ctx.candlesticks(
            sym,
            to_lb_period(period),
            CN_POLL_TAIL_COUNT,
            AdjustType.NoAdjust,
            to_lb_session(sess),
        )
        lb_bars = [from_lb_candlestick(sym, period, c) for c in raw]
        if is_lb_bars_delayed(lb_bars, period, now_utc):
            self._cn_lb_delayed.add(sym)
            self.console.print(
                f"  [yellow]↻[/yellow] 检测到 [bold]{sym}[/bold] 长桥为 15 分钟延时行情，"
                f"自动切换东财/腾讯 0 延迟双源对齐落库"
            )
            try:
                provider, rt_bars = await self._cn_feed.fetch_bars(
                    sym,
                    period,
                    limit=CN_POLL_TAIL_COUNT,
                    rotate_providers=(len(self._cn_lb_delayed) >= 2),
                )
                return f"poll:{provider}", rt_bars
            except Exception as exc:
                self.console.print(
                    f"[yellow]A 股双源补拉 {sym} 失败（暂沿用长桥）: {exc}[/yellow]"
                )
        return "poll:lb", lb_bars

    async def _poll_cn_bars_once(
        self,
        quote_ctx: AsyncQuoteContext,
        cn_subs: list[tuple[str, Period, TradeSessionFilter]],
        *,
        now_utc: datetime | None = None,
        mono_now: float | None = None,
    ) -> int:
        """Poll recent candlesticks for WS-silent CN intraday symbols and emit newly closed bars."""
        now = now_utc or datetime.now(timezone.utc)
        if not is_cn_intraday_poll_window(now):
            return 0

        mono = time.monotonic() if mono_now is None else mono_now
        emitted = 0
        for idx, (sym, period, sess) in enumerate(cn_subs):
            if self._stop_event.is_set():
                break

            key = (sym, period)
            silence_threshold = max(
                self._cn_poll_ws_silence_seconds,
                PERIOD_SECONDS.get(period, 60) + 30.0,
            )
            last_ws = self._last_ws_push_at.get(key)
            if last_ws is not None and (mono - last_ws) < silence_threshold:
                continue

            if idx > 0 and self._cn_poll_pacing_seconds > 0:
                await asyncio.sleep(self._cn_poll_pacing_seconds)

            try:
                source, parsed = await self._fetch_cn_poll_bars(quote_ctx, sym, period, sess, now)
            except Exception as exc:
                self.console.print(f"[yellow]A 股兜底轮询 {sym} ({period.value}) 失败: {exc}[/yellow]")
                continue

            closed = extract_closed_bars(parsed, period, now)
            if not closed:
                continue

            last_ts = self._last_emitted_ts.get(key)
            if last_ts is None:
                # Never replay historical bars if warmup had no cache; only emit the latest closed bar
                candidates = [closed[-1]]
            else:
                candidates = [b for b in closed if b.timestamp > last_ts]

            for bar in candidates:
                if await self._process_confirmed_bar(bar, period, source=source):
                    emitted += 1
        return emitted

    async def _cn_fallback_poll_loop(
        self,
        quote_ctx: AsyncQuoteContext,
        cn_subs: list[tuple[str, Period, TradeSessionFilter]],
    ) -> None:
        """Align wakeups to `:05` past each minute and poll silent CN intraday subscriptions."""
        while not self._stop_event.is_set():
            wait_sec = _seconds_until_next_poll_tick(datetime.now(timezone.utc))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
                break
            except asyncio.TimeoutError:
                pass

            if self._stop_event.is_set():
                break
            try:
                await self._poll_cn_bars_once(quote_ctx, cn_subs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.console.print(f"[yellow]A 股兜底轮询循环异常（将自动重试）: {exc}[/yellow]")

    async def _poll_us_extended_once(
        self,
        quote_ctx: AsyncQuoteContext,
        us_subs: list[tuple[str, Period, TradeSessionFilter]],
        *,
        now_utc: datetime | None = None,
        mono_now: float | None = None,
        silence_seconds: float = 180.0,
    ) -> int:
        """Backfill silent US 23/5 (`session=all`) streams (e.g. right after the 20:00–21:00 ET break)."""
        now = now_utc or datetime.now(timezone.utc)
        if is_us_maintenance_window(now):
            return 0
        mono = time.monotonic() if mono_now is None else mono_now
        emitted = 0
        for idx, (sym, period, sess) in enumerate(us_subs):
            if self._stop_event.is_set():
                break
            key = (sym, period)
            threshold = max(silence_seconds, PERIOD_SECONDS.get(period, 60) * 2.5)
            last_ws = self._last_ws_push_at.get(key)
            if last_ws is not None and (mono - last_ws) < threshold:
                continue
            if idx > 0:
                await asyncio.sleep(0.15)
            try:
                raw = await quote_ctx.candlesticks(
                    sym,
                    to_lb_period(period),
                    CN_POLL_TAIL_COUNT,
                    AdjustType.NoAdjust,
                    to_lb_session(sess),
                )
            except Exception as exc:
                self.console.print(f"[yellow]美股 23h 断流巡检补拉 {sym} 失败: {exc}[/yellow]")
                continue
            parsed = [from_lb_candlestick(sym, period, c) for c in raw]
            closed = extract_closed_bars(parsed, period, now)
            if not closed:
                continue
            last_ts = self._last_emitted_ts.get(key)
            candidates = [closed[-1]] if last_ts is None else [b for b in closed if b.timestamp > last_ts]
            for bar in candidates:
                if await self._process_confirmed_bar(bar, period, source="poll:us23"):
                    emitted += 1
        return emitted

    async def _us_extended_watchdog_loop(
        self,
        quote_ctx: AsyncQuoteContext,
        us_subs: list[tuple[str, Period, TradeSessionFilter]],
    ) -> None:
        """Periodic health check for US 23/5 subscriptions across daily maintenance transitions."""
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
                break
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            try:
                await self._poll_us_extended_once(quote_ctx, us_subs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.console.print(f"[yellow]美股 23h 巡检循环异常（将自动重试）: {exc}[/yellow]")

    def _reconcile_zero_broker_paper_positions(self, broker_qty_by_sym: dict[str, int]) -> int:
        """Close out stale local shadow paper positions whose broker quantity is already 0."""
        if (
            self.order_manager is None
            or self.order_manager.mode != ExecutionMode.PAPER
            or self.order_manager.shadow_only
        ):
            return 0
        managed_strats = {strat.name for strat, _, _ in self.strategies}
        if not managed_strats:
            return 0
        try:
            open_rows = self.order_manager.state_db.list_paper_positions(only_open=True)
        except Exception:
            return 0
        reconciled = 0
        now_iso = datetime.now(timezone.utc).isoformat()
        for r in open_rows:
            strat_name = str(r.get("strategy", ""))
            sym = str(r.get("symbol", "")).upper()
            qty = int(r.get("quantity") or 0)
            if strat_name not in managed_strats or qty <= 0 or sym not in broker_qty_by_sym:
                continue
            if broker_qty_by_sym[sym] > 0:
                continue
            fill_px = float(r.get("last_price") or r.get("avg_cost") or 0.0)
            mkt = Market.from_symbol(sym)
            ccy = str(r.get("currency") or ("HKD" if mkt == Market.HK else ("CNY" if mkt == Market.CN else "USD")))
            self.order_manager.state_db.record_paper_ledger_trade(
                trade_id=f"reconcile:startup:{strat_name}:{sym}:{now_iso}",
                strategy=strat_name,
                symbol=sym,
                market=mkt.value,
                currency=ccy,
                side=SignalSide.SELL.value,
                quantity=qty,
                fill_price=fill_px,
                fees=0.0,
                broker_order_id=None,
                broker_status="RECONCILED_ZERO_AT_BROKER",
                reason="启动对账：券商模拟盘持仓已为 0，自动核销本地残留影子持仓",
                executed_at=now_iso,
            )
            reconciled += 1
            msg = f"启动对账核销残留影子持仓：{strat_name} {sym} x{qty}（券商模拟盘持仓为 0）"
            self.console.print(f"  [yellow]↻[/yellow] {msg}")
            self._emit_event("warning", msg, symbol=sym, strategy=strat_name)
        return reconciled

    async def _sync_broker_positions_into_ctx(self, subs: list[tuple[str, Period, TradeSessionFilter]]) -> None:
        """Seed `self.ctx.positions` from broker positions on startup so restarts never drop open-trade tracking."""
        if (
            self.order_manager is None
            or self.order_manager.mode == ExecutionMode.SIGNAL_ONLY
            or self.order_manager.shadow_only
            or self.order_manager.trade_ctx is None
        ):
            return
        sub_syms = {sym.upper() for sym, _, _ in subs}
        for sym in sub_syms:
            self.ctx.positions.setdefault(
                sym,
                Position(symbol=sym, market=Market.from_symbol(sym), quantity=0, available_quantity=0),
            )
        try:
            resp = await self.order_manager.trade_ctx.stock_positions(sorted(sub_syms))
            broker_qty_by_sym: dict[str, int] = {sym: 0 for sym in sub_syms}
            for ch in getattr(resp, "channels", []):
                for p in getattr(ch, "positions", []):
                    sym = str(p.symbol).upper()
                    if sym in sub_syms:
                        qty = int(float(p.quantity))
                        avail = int(float(p.available_quantity))
                        cost = float(getattr(p, "cost_price", 0.0) or 0.0)
                        broker_qty_by_sym[sym] = qty
                        self.ctx.positions[sym] = Position(
                            symbol=sym,
                            market=Market.from_symbol(sym),
                            quantity=qty,
                            available_quantity=avail,
                            avg_cost=cost,
                        )
            if self.order_manager.mode == ExecutionMode.PAPER:
                self._reconcile_zero_broker_paper_positions(broker_qty_by_sym)
        except Exception as exc:
            self.console.print(f"[yellow]同步账户持仓到策略上下文失败（继续运行）: {exc}[/yellow]")

    async def run(self, duration_seconds: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        quote_ctx = AsyncQuoteContext.create(self.sdk_config, loop_=loop)
        self._quote_ctx = quote_ctx

        for strat, _, _ in self.strategies:
            strat.on_init(self.ctx)

        subs = self._collect_subscriptions()
        if not subs:
            self.console.print("[yellow]没有启用的策略标的，QuoteHub 退出。[/yellow]")
            return

        await self._sync_broker_positions_into_ctx(subs)

        self.console.print(f"[bold green]Cairn QuoteHub 启动[/bold green] — 准备预热并订阅 {len(subs)} 路实时 K 线...")
        self._log_hydrated_paper_positions()
        quote_ctx.set_on_candlestick(self._handle_candlestick_push)

        for sym, period, sess in subs:
            if self._stop_event.is_set():
                break
            warmed = await self._warmup_symbol(quote_ctx, sym, period, sess)
            if self._stop_event.is_set():
                break
            await quote_ctx.subscribe_candlesticks(sym, to_lb_period(period), to_lb_session(sess))
            self.console.print(
                f"  [green]✓[/green] 已订阅 [bold]{sym}[/bold] ({period.value}, {sess.value}) · 预热 {warmed} 根"
            )

        cn_intraday_subs = [
            (sym, period, sess)
            for sym, period, sess in subs
            if Market.from_symbol(sym) == Market.CN and period.is_intraday
        ]
        us_extended_subs = [
            (sym, period, sess)
            for sym, period, sess in subs
            if Market.from_symbol(sym) == Market.US
            and period.is_intraday
            and sess == TradeSessionFilter.ALL
        ]
        poll_task: asyncio.Task[None] | None = None
        us_watchdog_task: asyncio.Task[None] | None = None
        if self.cn_poll_fallback and cn_intraday_subs and not self._stop_event.is_set():
            poll_task = asyncio.create_task(
                self._cn_fallback_poll_loop(quote_ctx, cn_intraday_subs),
                name="cairn-cn-fallback-poll",
            )
            self.console.print(
                f"  [cyan]↻[/cyan] 已启用 A 股盘中智能兜底轮询（{len(cn_intraday_subs)} 路："
                f"中华通走长桥，延时标的走东财/腾讯双源对齐落库）"
            )
        if us_extended_subs and not self._stop_event.is_set():
            us_watchdog_task = asyncio.create_task(
                self._us_extended_watchdog_loop(quote_ctx, us_extended_subs),
                name="cairn-us-23h-watchdog",
            )
            self.console.print(
                f"  [cyan]↻[/cyan] 已启用美股 23h 维护窗断流守护（{len(us_extended_subs)} 路，跳过美东 20:00–21:00 维护窗）"
            )

        self.console.print("[bold cyan]实时监控运行中（按 Ctrl+C 停止）...[/bold cyan]")
        try:
            if duration_seconds is not None and duration_seconds > 0:
                await asyncio.wait_for(self._stop_event.wait(), timeout=duration_seconds)
            else:
                await self._stop_event.wait()
        except asyncio.TimeoutError:
            pass
        finally:
            for bg_task in (poll_task, us_watchdog_task):
                if bg_task is not None and not bg_task.done():
                    bg_task.cancel()
                    try:
                        await bg_task
                    except asyncio.CancelledError:
                        pass
            if self._owns_cn_feed:
                try:
                    await self._cn_feed.aclose()
                except Exception:
                    pass
            for sym, period, _ in subs:
                try:
                    await quote_ctx.unsubscribe_candlesticks(sym, to_lb_period(period))
                except Exception:
                    pass
            self._quote_ctx = None
            self.console.print(
                f"[bold]Cairn QuoteHub 已停止[/bold]（本次累计接收 Confirmed Bar: {self.bars_received}"
                + (f"，其中 A 股兜底补拉: {self.polled_bars_received}" if self.polled_bars_received else "")
                + "）"
            )

    def stop(self) -> None:
        self._stop_event.set()
