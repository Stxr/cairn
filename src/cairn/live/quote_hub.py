"""Single-WebSocket QuoteHub streaming confirmed 1m bars into local cache, strategies, and notifiers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from longbridge.openapi import AdjustType, AsyncQuoteContext, Config, PushCandlestick
from rich.console import Console

from cairn.broker.auth import from_lb_candlestick, to_lb_period, to_lb_session
from cairn.core.models import Bar, ExecutionMode, Market, Period, TradeSessionFilter
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OrderManager
from cairn.notify.dispatcher import SignalDispatcher
from cairn.strategy.base import BaseStrategy, StrategyContext

MAX_WS_SUBSCRIPTIONS = 500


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

        self.ctx = StrategyContext(max_history=max(warmup_bars + 100, 400))
        self._quote_ctx: AsyncQuoteContext | None = None
        self._cn_delay_warned: set[str] = set()
        self._stop_event = asyncio.Event()
        self.bars_received: int = 0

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
        # 1) Load recent cached bars from local Parquet
        cached = self.store.load_bars(symbol, period, session=session)
        tail_cached = cached[-self.warmup_bars :] if cached else []
        for b in tail_cached:
            self.ctx.push_bar(b)

        # 2) Top up any gap from latest `candlesticks` pull (no history 60/30s slow cap)
        try:
            raw = await quote_ctx.candlesticks(
                symbol,
                to_lb_period(period),
                min(self.warmup_bars, 1000),
                AdjustType.NoAdjust,
                to_lb_session(session),
            )
            fresh = [from_lb_candlestick(symbol, period, c) for c in raw]
            fresh.sort(key=lambda b: b.timestamp)
            if fresh:
                self.store.save_bars(fresh, session=session)
                for b in fresh[-self.warmup_bars :]:
                    self.ctx.push_bar(b)
                return len(fresh)
        except Exception as exc:
            self.console.print(f"[yellow]预热拉取 {symbol} 最新 K 线失败（将沿用本地缓存）: {exc}[/yellow]")
        return len(tail_cached)

    async def _handle_candlestick_push(self, symbol: str, event: PushCandlestick) -> None:
        # Only react to Confirmed (closed) bars so signals don't flicker mid-minute
        if not getattr(event, "is_confirmed", True):
            return

        sym = symbol.upper()
        # Map pushed period back to Cairn Period
        matched_period = Period.MIN_1
        for _, p, syms in self.strategies:
            if sym in [s.upper() for s in syms]:
                matched_period = p
                break

        bar: Bar = from_lb_candlestick(sym, matched_period, event.candlestick)
        self.bars_received += 1

        # Detect CN 15-min overseas IP delay on first confirmed bar
        if bar.market == Market.CN and sym not in self._cn_delay_warned:
            lag_sec = (datetime.now(timezone.utc) - bar.timestamp).total_seconds()
            if lag_sec > 180:
                self._cn_delay_warned.add(sym)
                warn_msg = (
                    f"A 股延迟告警：{sym} 推送延迟约 {lag_sec / 60:.1f} 分钟。"
                    f"若在国内网络建议在连接设置中将节点切换为 cn。"
                )
                self.console.print(f"[bold yellow]⚠ {warn_msg}[/bold yellow]")
                self._emit_event("warning", warn_msg, symbol=sym, lag_minutes=round(lag_sec / 60, 1))

        # Persist confirmed live bar into local deterministic Parquet cache
        sess = self.symbol_sessions.get(sym, TradeSessionFilter.INTRADAY)
        self.store.save_bars([bar], session=sess)
        self.ctx.push_bar(bar)

        self.console.print(
            f"[dim]{bar.timestamp.strftime('%H:%M:%S UTC')}[/dim] "
            f"[cyan]{sym}[/cyan] ({matched_period.value}) "
            f"O={bar.open:.3f} H={bar.high:.3f} L={bar.low:.3f} C=[bold]{bar.close:.3f}[/bold] "
            f"V={bar.volume:,}"
        )
        self._emit_event(
            "bar",
            f"{sym} ({matched_period.value}) 收盘定型 C={bar.close:.3f} V={bar.volume:,}",
            symbol=sym,
            period=matched_period.value,
            close=bar.close,
            volume=bar.volume,
        )

        # Evaluate matching strategies
        for strat, period, syms in self.strategies:
            if period != matched_period or sym not in [s.upper() for s in syms]:
                continue
            signals = strat.on_bar(bar, self.ctx)
            for sig in signals:
                await self.dispatcher.dispatch(sig)
                self._emit_event(
                    "signal",
                    f"{sig.side.value} {sig.symbol} @ {sig.price:.3f} ({sig.strategy}): {sig.reason}",
                    symbol=sig.symbol,
                    side=sig.side.value,
                    strategy=sig.strategy,
                )
                if (
                    self.order_manager is not None
                    and self.order_manager.mode != ExecutionMode.SIGNAL_ONLY
                ):
                    # OrderManager internally hard-blocks CN and enforces risk guardrails
                    self.console.print(
                        f"[dim]信号 {sig.signal_id} 已记录（执行模式: {self.order_manager.mode.value}）[/dim]"
                    )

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

        self.console.print(f"[bold green]Cairn QuoteHub 启动[/bold green] — 准备预热并订阅 {len(subs)} 路实时 K 线...")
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

        self.console.print("[bold cyan]实时监控运行中（按 Ctrl+C 停止）...[/bold cyan]")
        try:
            if duration_seconds is not None and duration_seconds > 0:
                await asyncio.wait_for(self._stop_event.wait(), timeout=duration_seconds)
            else:
                await self._stop_event.wait()
        except asyncio.TimeoutError:
            pass
        finally:
            for sym, period, _ in subs:
                try:
                    await quote_ctx.unsubscribe_candlesticks(sym, to_lb_period(period))
                except Exception:
                    pass
            self.console.print(
                f"[bold]Cairn QuoteHub 已停止[/bold]（本次累计接收 Confirmed Bar: {self.bars_received}）"
            )

    def stop(self) -> None:
        self._stop_event.set()
