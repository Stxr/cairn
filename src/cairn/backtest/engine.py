"""Event-driven bar-by-bar backtest engine with HK/US/CN market rule fidelity."""

from __future__ import annotations

import uuid
from typing import Any

from cairn.backtest.market_rules import MarketRule, get_market_rule
from cairn.backtest.metrics import BacktestResult, EquityPoint, compute_metrics
from cairn.core.models import (
    MARKET_TIMEZONES,
    Bar,
    Fill,
    Market,
    Period,
    Position,
    Signal,
    SignalSide,
)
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
        position_pct: float = 0.995,
        slippage_bps: float = 2.0,
        lot_size: int | None = None,
        cash_yield_annual: float = 0.0,
    ) -> None:
        self.initial_capital = initial_capital
        self.position_pct = max(0.1, min(1.0, float(position_pct)))
        self.slippage_bps = slippage_bps
        self.lot_size = lot_size
        self.cash_yield_annual = max(0.0, float(cash_yield_annual))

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

        daily_cash_rate = (
            (1.0 + self.cash_yield_annual) ** (1.0 / 242.0) - 1.0
            if self.cash_yield_annual > 0.0
            else 0.0
        )

        for bar in bars:
            local_day = bar.trading_date_str

            # New local trading day transition: release CN T+1 locked shares & accrue idle cash yield
            if current_local_day is None:
                current_local_day = local_day
            elif local_day != current_local_day:
                prev_day_close = last_close_of_day
                current_local_day = local_day
                pos.available_quantity = pos.quantity
                if daily_cash_rate > 0.0 and cash > 0.0:
                    cash *= 1.0 + daily_cash_rate

            def _is_limit_blocked(action_side: SignalSide) -> bool:
                if rule.price_limit_pct is None or not prev_day_close or prev_day_close <= 0:
                    return False
                up_lim = prev_day_close * (1.0 + rule.price_limit_pct - 0.0005)
                dn_lim = prev_day_close * (1.0 - rule.price_limit_pct + 0.0005)
                if action_side == SignalSide.BUY and bar.open >= up_lim:
                    return True
                if action_side == SignalSide.SELL and bar.open <= dn_lim:
                    return True
                return False

            def _exec_sell(
                desired_qty: int,
                *,
                ref_price: float | None = None,
                reason_text: str = "",
            ) -> bool:
                nonlocal cash, rejected_orders
                if _is_limit_blocked(SignalSide.SELL):
                    rejected_orders += 1
                    return False
                if pos.available_quantity <= 0:
                    rejected_orders += 1
                    return False
                qty = min(pos.available_quantity, desired_qty)
                if qty <= 0:
                    return False
                base_px = bar.open if ref_price is None else ref_price
                exec_px = rule.apply_slippage(SignalSide.SELL, base_px, session=bar.session)
                comm, stamp = rule.calc_fees(SignalSide.SELL, qty, exec_px)
                proceeds = qty * exec_px - comm - stamp
                cash += proceeds
                pos.quantity -= qty
                pos.available_quantity -= qty
                if pos.quantity == 0:
                    pos.avg_cost = 0.0
                    ctx.clear_stop_loss(sym)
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
                        slippage_cost=abs(exec_px - base_px) * qty,
                        timestamp=bar.timestamp,
                        strategy=strategy.name,
                        reason=reason_text,
                    )
                )
                return True

            # 1. Execute pending signals from previous bar at THIS bar's open (zero look-ahead)
            just_bought = False
            # In US extended/overnight sessions, defer fill across 0-volume placeholder bars
            can_fill_bar = not (bar.market == Market.US and not bar.is_rth and bar.volume <= 0)
            if pending_signals and can_fill_bar:
                sig = pending_signals[-1]
                pending_signals.clear()

                def _exec_buy(budget: float) -> None:
                    nonlocal cash, rejected_orders, just_bought
                    if _is_limit_blocked(SignalSide.BUY):
                        rejected_orders += 1
                        return
                    exec_px = rule.apply_slippage(SignalSide.BUY, bar.open, session=bar.session)
                    raw_qty = int(budget // exec_px) if exec_px > 0 else 0
                    qty = rule.round_quantity(raw_qty, lot_size=self.lot_size)
                    if qty <= 0:
                        return
                    comm, stamp = rule.calc_fees(SignalSide.BUY, qty, exec_px)
                    total_cost = qty * exec_px + comm + stamp
                    lot_step = self.lot_size or rule.default_lot_size
                    while qty > 0 and total_cost > cash:
                        qty -= lot_step
                        if qty <= 0:
                            break
                        comm, stamp = rule.calc_fees(SignalSide.BUY, qty, exec_px)
                        total_cost = qty * exec_px + comm + stamp
                    if qty > 0 and total_cost <= cash:
                        prev_notional = pos.quantity * pos.avg_cost
                        cash -= total_cost
                        pos.quantity += qty
                        if not rule.t_plus_one:
                            pos.available_quantity += qty
                        pos.avg_cost = (prev_notional + total_cost) / pos.quantity
                        pos.last_buy_trade_date = local_day
                        just_bought = True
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

                if sig.target_weight is not None:
                    tw = max(0.0, min(1.0, float(sig.target_weight)))
                    if tw <= 1e-6:
                        if pos.quantity > 0:
                            _exec_sell(pos.available_quantity, reason_text=sig.reason)
                    else:
                        total_eq_open = cash + pos.quantity * bar.open
                        target_val = total_eq_open * tw * self.position_pct
                        cur_val = pos.quantity * bar.open
                        diff_val = target_val - cur_val
                        if diff_val > 0.0:
                            _exec_buy(min(cash, diff_val))
                        elif diff_val < 0.0 and pos.quantity > 0:
                            exec_px_est = rule.apply_slippage(SignalSide.SELL, bar.open, session=bar.session)
                            raw_sell = int((-diff_val) // exec_px_est) if exec_px_est > 0 else 0
                            sell_qty = rule.round_quantity(raw_sell, lot_size=self.lot_size)
                            if sell_qty > 0:
                                _exec_sell(sell_qty, reason_text=sig.reason)
                elif sig.side == SignalSide.BUY and pos.quantity == 0:
                    _exec_buy(cash * self.position_pct)
                elif sig.side == SignalSide.SELL and pos.quantity > 0:
                    _exec_sell(pos.available_quantity, reason_text=sig.reason)

            # 1b. Check resting protective stop-loss armed strictly BEFORE this bar opened (zero look-ahead)
            if not just_bought and pos.quantity > 0 and pos.available_quantity > 0:
                stop_info = ctx.get_stop_loss(sym)
                if stop_info is not None:
                    stop_px, stop_reason = stop_info
                    if stop_px > 0.0 and bar.low <= stop_px:
                        # Honest gap-down fill: if bar opens below stop_px, fill at bar.open; else at stop_px
                        touch_px = min(bar.open, stop_px)
                        if _exec_sell(
                            pos.available_quantity,
                            ref_price=touch_px,
                            reason_text=stop_reason,
                        ):
                            ctx.clear_stop_loss(sym)
                            ctx.mark_stop_triggered(sym, bar.timestamp)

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

            # 3. Let strategy evaluate newly closed bar (respecting strategy session filter)
            if strategy.accepts_bar_session(bar):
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
            position_pct=self.position_pct,
            cash_yield_annual=self.cash_yield_annual,
        )
