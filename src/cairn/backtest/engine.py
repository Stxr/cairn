"""Event-driven bar-by-bar backtest engine with HK/US/CN market rule fidelity."""

from __future__ import annotations

import uuid
from typing import Any

from cairn.backtest.market_rules import MarketRule, get_market_rule
from cairn.backtest.metrics import BacktestResult, EquityPoint, compute_metrics
from cairn.core.models import Bar, Fill, Market, Period, Position, Signal, SignalSide
from cairn.data.storage import MARKET_TIMEZONES
from cairn.strategy.base import BaseStrategy, StrategyContext


class BacktestEngine:
    """Zero-lookahead event-driven backtester.

    - Strategy receives bar `t` close in `on_bar(bar, ctx)`.
    - Emitted signals execute at bar `t+1` open price + configured slippage.
    - Enforces CN T+1 settlement, CN 10%/20% daily price limits, HK lot size, and US/HK/CN fees.
    """

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        position_pct: float = 0.95,
        slippage_bps: float = 2.0,
        lot_size: int | None = None,
    ) -> None:
        self.initial_capital = initial_capital
        self.position_pct = position_pct
        self.slippage_bps = slippage_bps
        self.lot_size = lot_size

    def run(
        self,
        symbol: str,
        period: Period,
        bars: list[Bar],
        strategy: BaseStrategy,
        *,
        record_indicators: bool = False,
        initial_state: dict[str, Any] | None = None,
    ) -> BacktestResult:
        sym = symbol.upper()
        market = Market.from_symbol(sym)
        rule: MarketRule = get_market_rule(market, sym, slippage_bps=self.slippage_bps)
        tz = MARKET_TIMEZONES[market]

        ctx = StrategyContext(max_history=600, record_indicators=record_indicators)
        if initial_state:
            ctx.state.update(initial_state)
        pos = Position(symbol=sym, market=market, quantity=0, available_quantity=0)
        ctx.positions[sym] = pos
        strategy.on_init(ctx)

        cash = self.initial_capital
        fills: list[Fill] = []
        equity_curve: list[EquityPoint] = []
        pending_signals: list[Signal] = []
        rejected_orders = 0

        peak_equity = self.initial_capital
        first_close = bars[0].close if bars else 1.0
        current_local_day: str | None = None
        prev_day_close: float | None = None
        last_close_of_day: float | None = None

        for bar in bars:
            local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

            # New local trading day transition: release CN T+1 locked shares & record prev day close
            if current_local_day is None:
                current_local_day = local_day
            elif local_day != current_local_day:
                prev_day_close = last_close_of_day
                current_local_day = local_day
                pos.available_quantity = pos.quantity

            # 1. Execute pending signals from previous bar at THIS bar's open (zero look-ahead)
            if pending_signals:
                sig = pending_signals[-1]
                pending_signals.clear()
                exec_px = rule.apply_slippage(sig.side, bar.open)

                # CN daily price limit check (limit-up blocks BUY, limit-down blocks SELL)
                blocked_by_limit = False
                if rule.price_limit_pct is not None and prev_day_close and prev_day_close > 0:
                    up_lim = prev_day_close * (1.0 + rule.price_limit_pct - 0.0005)
                    dn_lim = prev_day_close * (1.0 - rule.price_limit_pct + 0.0005)
                    if sig.side == SignalSide.BUY and bar.open >= up_lim:
                        blocked_by_limit = True
                    elif sig.side == SignalSide.SELL and bar.open <= dn_lim:
                        blocked_by_limit = True

                if blocked_by_limit:
                    rejected_orders += 1
                elif sig.side == SignalSide.BUY and pos.quantity == 0:
                    budget = cash * self.position_pct
                    raw_qty = int(budget // exec_px) if exec_px > 0 else 0
                    qty = rule.round_quantity(raw_qty, lot_size=self.lot_size)
                    if qty > 0:
                        comm, stamp = rule.calc_fees(SignalSide.BUY, qty, exec_px)
                        total_cost = qty * exec_px + comm + stamp
                        # Shrink by 1 lot if fees push slightly over cash
                        lot_step = self.lot_size or rule.default_lot_size
                        while qty > 0 and total_cost > cash:
                            qty -= lot_step
                            if qty <= 0:
                                break
                            comm, stamp = rule.calc_fees(SignalSide.BUY, qty, exec_px)
                            total_cost = qty * exec_px + comm + stamp
                        if qty > 0 and total_cost <= cash:
                            cash -= total_cost
                            pos.quantity = qty
                            pos.available_quantity = 0 if rule.t_plus_one else qty
                            pos.avg_cost = total_cost / qty
                            pos.last_buy_trade_date = local_day
                            fills.append(
                                Fill(
                                    fill_id=uuid.uuid4().hex[:12],
                                    symbol=sym,
                                    market=market,
                                    side=SignalSide.BUY,
                                    quantity=qty,
                                    price=exec_px,
                                    commission=comm,
                                    stamp_duty=stamp,
                                    slippage_cost=abs(exec_px - bar.open) * qty,
                                    timestamp=bar.timestamp,
                                    strategy=strategy.name,
                                    reason=sig.reason,
                                )
                            )
                elif sig.side == SignalSide.SELL and pos.quantity > 0:
                    if pos.available_quantity <= 0:
                        # Blocked by CN T+1
                        rejected_orders += 1
                    else:
                        qty = pos.available_quantity
                        comm, stamp = rule.calc_fees(SignalSide.SELL, qty, exec_px)
                        proceeds = qty * exec_px - comm - stamp
                        cash += proceeds
                        pos.quantity -= qty
                        pos.available_quantity -= qty
                        if pos.quantity == 0:
                            pos.avg_cost = 0.0
                        fills.append(
                            Fill(
                                fill_id=uuid.uuid4().hex[:12],
                                symbol=sym,
                                market=market,
                                side=SignalSide.SELL,
                                quantity=qty,
                                price=exec_px,
                                commission=comm,
                                stamp_duty=stamp,
                                slippage_cost=abs(exec_px - bar.open) * qty,
                                timestamp=bar.timestamp,
                                strategy=strategy.name,
                                reason=sig.reason,
                            )
                        )

            # 2. Mark-to-market & push bar to strategy context
            pos.last_price = bar.close
            last_close_of_day = bar.close
            ctx.push_bar(bar)

            equity = cash + pos.quantity * bar.close
            peak_equity = max(peak_equity, equity)
            dd_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0
            bh_eq = self.initial_capital * (bar.close / first_close) if first_close > 0 else self.initial_capital
            equity_curve.append(
                EquityPoint(
                    timestamp=bar.timestamp,
                    equity=equity,
                    benchmark_equity=bh_eq,
                    drawdown_pct=dd_pct,
                )
            )

            # 3. Let strategy evaluate newly closed bar
            emitted = strategy.on_bar(bar, ctx)
            if emitted:
                pending_signals.extend(emitted)

        ind_series = ctx.get_indicator_series() if record_indicators else {}
        ind_panes = {k: strategy.indicator_pane(k) for k in ind_series}

        return compute_metrics(
            symbol=sym,
            market=market,
            period=period,
            strategy_name=strategy.name,
            initial_capital=self.initial_capital,
            equity_curve=equity_curve,
            fills=fills,
            rejected_orders=rejected_orders,
            indicator_series=ind_series,
            indicator_panes=ind_panes,
        )
