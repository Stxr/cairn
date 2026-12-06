"""Multi-asset shared-cash portfolio backtest engine.

Design principles (Occam's Razor):
- Reuses every existing `BaseStrategy.on_bar(bar, ctx)`, `MarketRule`, and `compute_metrics`.
- Zero look-ahead: strategies evaluate bar `t` close and emit target weights (or binary BUY/SELL);
  rebalancing executes on bar `t+1` open (sells first to free cash, then buys).
- Supports heterogeneous basket allocations (e.g. 50% 510300.SH + 50% 159915.SZ),
  periodic drift rebalancing (`rebalance_days`), and optional idle cash yield (e.g. 2% MMF).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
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
    resolve_trading_date_str,
)
from cairn.strategy.base import BaseStrategy, StrategyContext


@dataclass(frozen=True)
class PortfolioAllocation:
    """Single leg in a multi-asset portfolio basket."""

    symbol: str
    weight: float  # Unnormalized or normalized positive weight (e.g. 0.5)
    lot_size: int | None = None


@dataclass
class PortfolioAssetSummary:
    """Per-symbol attribution and latest actionable target weight."""

    symbol: str
    market: str
    allocation_weight: float
    bars_count: int
    trades: int
    total_fees: float
    buy_hold_return_pct: float
    avg_exposure_pct: float
    final_quantity: int
    final_price: float
    final_market_value: float
    final_weight_pct: float
    latest_signal_weight: float
    latest_target_portfolio_pct: float
    latest_reason: str = ""


@dataclass
class PortfolioBacktestResult:
    """Portfolio-level backtest metrics plus per-asset breakdown and latest targets."""

    backtest: BacktestResult
    allocations: list[PortfolioAllocation]
    asset_summaries: list[PortfolioAssetSummary] = field(default_factory=list)
    avg_total_exposure_pct: float = 0.0
    final_cash: float = 0.0
    final_cash_pct: float = 0.0
    rebalance_days: int = 60
    rebalance_drift_threshold: float = 0.02
    position_pct: float = 0.995
    cash_yield_annual: float = 0.0
    indicators_by_symbol: dict[str, dict[str, list[tuple[datetime, float]]]] = field(default_factory=dict)
    indicator_panes_by_symbol: dict[str, dict[str, str]] = field(default_factory=dict)


class PortfolioBacktestEngine:
    """Event-driven multi-asset portfolio backtester with shared cash pool."""

    def __init__(
        self,
        initial_capital: float = 100_000.0,
        position_pct: float = 0.995,
        slippage_bps: float = 2.0,
        rebalance_days: int = 60,
        cash_yield_annual: float = 0.0,
        rebalance_drift_threshold: float = 0.02,
    ) -> None:
        self.initial_capital = initial_capital
        self.position_pct = max(0.1, min(1.0, position_pct))
        self.slippage_bps = slippage_bps
        self.rebalance_days = max(0, int(rebalance_days))
        self.cash_yield_annual = max(0.0, float(cash_yield_annual))
        self.rebalance_drift_threshold = max(0.0, float(rebalance_drift_threshold))

    def run(
        self,
        *,
        allocations: list[PortfolioAllocation],
        period: Period,
        bars_by_symbol: dict[str, list[Bar]],
        strategies_by_symbol: dict[str, BaseStrategy],
        strategy_label: str,
        initial_state: dict[str, Any] | None = None,
        record_indicators: bool = False,
    ) -> PortfolioBacktestResult:
        if not allocations:
            raise ValueError("allocations must not be empty")

        norm_allocs: list[PortfolioAllocation] = []
        raw_total = sum(max(0.0, a.weight) for a in allocations)
        if raw_total <= 0.0:
            raise ValueError("total allocation weight must be positive")
        for a in allocations:
            sym = a.symbol.upper().strip()
            if a.weight <= 0.0:
                continue
            if sym not in bars_by_symbol or not bars_by_symbol[sym]:
                raise ValueError(f"Missing bars for portfolio symbol '{sym}'")
            if sym not in strategies_by_symbol:
                raise ValueError(f"Missing strategy for portfolio symbol '{sym}'")
            norm_allocs.append(
                PortfolioAllocation(symbol=sym, weight=a.weight / raw_total, lot_size=a.lot_size)
            )

        # Build aligned union timeline across all symbols
        bar_lookup: dict[str, dict[datetime, Bar]] = {}
        all_ts_set: set[datetime] = set()
        for a in norm_allocs:
            sym_bars = bars_by_symbol[a.symbol]
            m = {b.timestamp: b for b in sym_bars}
            bar_lookup[a.symbol] = m
            all_ts_set.update(m.keys())
        timeline = sorted(all_ts_set)
        if not timeline:
            raise ValueError("Portfolio timeline has no bars")

        # Determine primary market (CN if all CN, else first asset's market)
        markets = [Market.from_symbol(a.symbol) for a in norm_allocs]
        primary_market = markets[0]
        primary_tz = MARKET_TIMEZONES[primary_market]

        rules: dict[str, MarketRule] = {}
        positions: dict[str, Position] = {}
        contexts: dict[str, StrategyContext] = {}
        shared_state: dict[str, Any] = {}
        is_dynamic_alloc = any(
            getattr(strategies_by_symbol[a.symbol], "DYNAMIC_PORTFOLIO_ALLOCATION", False)
            for a in norm_allocs
        )
        for a in norm_allocs:
            mkt = Market.from_symbol(a.symbol)
            rules[a.symbol] = get_market_rule(mkt, a.symbol, slippage_bps=self.slippage_bps)
            pos = Position(symbol=a.symbol, market=mkt, quantity=0, available_quantity=0)
            positions[a.symbol] = pos
            ctx = StrategyContext(max_history=600, record_indicators=record_indicators)
            if initial_state:
                ctx.state.update(initial_state)
            ctx.state["_portfolio_contexts"] = contexts
            ctx.state["_portfolio_shared"] = shared_state
            ctx.positions[a.symbol] = pos
            contexts[a.symbol] = ctx
        for a in norm_allocs:
            strategies_by_symbol[a.symbol].on_init(contexts[a.symbol])

        def _effective_weight(alloc: PortfolioAllocation) -> float:
            if not is_dynamic_alloc:
                return alloc.weight * signal_weights[alloc.symbol]
            raw_sum = sum(signal_weights[x.symbol] for x in norm_allocs)
            if raw_sum > 1.0 + 1e-6:
                return signal_weights[alloc.symbol] / raw_sum
            return signal_weights[alloc.symbol]

        cash = self.initial_capital
        fills: list[Fill] = []
        equity_curve: list[EquityPoint] = []
        rejected_orders = 0
        peak_equity = self.initial_capital

        # Benchmark: static weighted buy-and-hold starting at each asset's first bar close
        first_close: dict[str, float] = {
            a.symbol: bars_by_symbol[a.symbol][0].close for a in norm_allocs
        }
        last_close: dict[str, float] = dict(first_close)
        prev_day_close: dict[str, float | None] = {a.symbol: None for a in norm_allocs}
        last_local_day: dict[str, str | None] = {a.symbol: None for a in norm_allocs}
        current_portfolio_day: str | None = None
        trading_day_count = 0

        # Signal weights per asset in [0.0, 1.0]; effective portfolio target = alloc.weight * signal_weight
        signal_weights: dict[str, float] = {a.symbol: 0.0 for a in norm_allocs}
        latest_reasons: dict[str, str] = {a.symbol: "初始空仓" for a in norm_allocs}
        pending_rebalance = False
        pending_reasons: dict[str, str] = {}

        # Per-asset accumulators
        asset_trades: dict[str, int] = {a.symbol: 0 for a in norm_allocs}
        asset_fees: dict[str, float] = {a.symbol: 0.0 for a in norm_allocs}
        asset_exposure_sum: dict[str, float] = {a.symbol: 0.0 for a in norm_allocs}
        total_exposure_sum = 0.0

        daily_cash_rate = (
            (1.0 + self.cash_yield_annual) ** (1.0 / 242.0) - 1.0
            if self.cash_yield_annual > 0.0
            else 0.0
        )

        for ts in timeline:
            port_day = resolve_trading_date_str(ts, primary_market)
            if current_portfolio_day is None:
                current_portfolio_day = port_day
                trading_day_count = 1
            elif port_day != current_portfolio_day:
                current_portfolio_day = port_day
                trading_day_count += 1
                if daily_cash_rate > 0.0 and cash > 0.0:
                    cash *= 1.0 + daily_cash_rate

            # Per-symbol day transition: release CN T+1 available_quantity & record prev_day_close
            present_bars: dict[str, Bar] = {}
            for a in norm_allocs:
                bar = bar_lookup[a.symbol].get(ts)
                if bar is None:
                    continue
                present_bars[a.symbol] = bar
                sym_day = bar.trading_date_str
                if last_local_day[a.symbol] is None:
                    last_local_day[a.symbol] = sym_day
                elif sym_day != last_local_day[a.symbol]:
                    prev_day_close[a.symbol] = last_close[a.symbol]
                    last_local_day[a.symbol] = sym_day
                    positions[a.symbol].available_quantity = positions[a.symbol].quantity

            # 1. Execute pending rebalance at THIS bar's open (SELLS first to free cash, then BUYS)
            if pending_rebalance and present_bars:
                pending_rebalance = False
                # Compute open-price mark-to-market total equity
                open_prices: dict[str, float] = {
                    a.symbol: (present_bars[a.symbol].open if a.symbol in present_bars else last_close[a.symbol])
                    for a in norm_allocs
                }
                total_eq_open = cash + sum(
                    positions[a.symbol].quantity * open_prices[a.symbol] for a in norm_allocs
                )

                # Compute desired dollar deltas for symbols trading on this bar
                sell_plan: list[tuple[PortfolioAllocation, float]] = []
                buy_plan: list[tuple[PortfolioAllocation, float]] = []
                for a in norm_allocs:
                    if a.symbol not in present_bars:
                        continue
                    eff_w = _effective_weight(a)
                    target_val = total_eq_open * eff_w * self.position_pct
                    cur_val = positions[a.symbol].quantity * open_prices[a.symbol]
                    diff_val = target_val - cur_val
                    if eff_w <= 1e-6 and positions[a.symbol].quantity > 0:
                        sell_plan.append((a, -cur_val))
                    elif diff_val < -1e-6 and positions[a.symbol].quantity > 0:
                        sell_plan.append((a, diff_val))
                    elif diff_val > 1e-6:
                        buy_plan.append((a, diff_val))

                def _limit_blocked(sym: str, bar_obj: Bar, side: SignalSide) -> bool:
                    rl = rules[sym]
                    pdc = prev_day_close[sym]
                    if rl.price_limit_pct is None or not pdc or pdc <= 0:
                        return False
                    up_lim = pdc * (1.0 + rl.price_limit_pct - 0.0005)
                    dn_lim = pdc * (1.0 - rl.price_limit_pct + 0.0005)
                    return (side == SignalSide.BUY and bar_obj.open >= up_lim) or (
                        side == SignalSide.SELL and bar_obj.open <= dn_lim
                    )

                # Execute sells first
                for a, neg_diff in sell_plan:
                    sym = a.symbol
                    bar_obj = present_bars[sym]
                    pos = positions[sym]
                    rl = rules[sym]
                    if _limit_blocked(sym, bar_obj, SignalSide.SELL):
                        rejected_orders += 1
                        continue
                    if pos.available_quantity <= 0:
                        rejected_orders += 1
                        continue
                    exec_px = rl.apply_slippage(SignalSide.SELL, bar_obj.open, session=bar_obj.session)
                    eff_w = _effective_weight(a)
                    if eff_w <= 1e-6:
                        qty = pos.available_quantity
                    else:
                        raw_sell = int((-neg_diff) // exec_px) if exec_px > 0 else 0
                        qty = min(pos.available_quantity, rl.round_quantity(raw_sell, lot_size=a.lot_size))
                    if qty <= 0:
                        continue
                    comm, stamp = rl.calc_fees(SignalSide.SELL, qty, exec_px)
                    proceeds = qty * exec_px - comm - stamp
                    cash += proceeds
                    pos.quantity -= qty
                    pos.available_quantity -= qty
                    if pos.quantity == 0:
                        pos.avg_cost = 0.0
                        contexts[sym].clear_stop_loss(sym)
                    reason_txt = pending_reasons.get(sym) or f"组合调仓至 {eff_w * 100:.1f}%"
                    fill = Fill(
                        fill_id=uuid.uuid4().hex[:12],
                        symbol=sym,
                        market=bar_obj.market,
                        side=SignalSide.SELL,
                        quantity=qty,
                        price=exec_px,
                        commission=comm,
                        stamp_duty=stamp,
                        slippage_cost=abs(exec_px - bar_obj.open) * qty,
                        timestamp=bar_obj.timestamp,
                        strategy=strategy_label,
                        reason=reason_txt,
                    )
                    fills.append(fill)
                    asset_trades[sym] += 1
                    asset_fees[sym] += fill.total_fee

                # Execute buys using available shared cash
                total_buy_need = sum(d for _, d in buy_plan)
                cash_scale = min(1.0, (cash / total_buy_need)) if total_buy_need > 0 else 0.0
                for a, pos_diff in buy_plan:
                    sym = a.symbol
                    bar_obj = present_bars[sym]
                    pos = positions[sym]
                    rl = rules[sym]
                    if _limit_blocked(sym, bar_obj, SignalSide.BUY):
                        rejected_orders += 1
                        continue
                    exec_px = rl.apply_slippage(SignalSide.BUY, bar_obj.open, session=bar_obj.session)
                    budget = min(cash, pos_diff * cash_scale)
                    raw_qty = int(budget // exec_px) if exec_px > 0 else 0
                    qty = rl.round_quantity(raw_qty, lot_size=a.lot_size)
                    if qty <= 0:
                        continue
                    comm, stamp = rl.calc_fees(SignalSide.BUY, qty, exec_px)
                    total_cost = qty * exec_px + comm + stamp
                    lot_step = a.lot_size or rl.default_lot_size
                    while qty > 0 and total_cost > cash:
                        qty -= lot_step
                        if qty <= 0:
                            break
                        comm, stamp = rl.calc_fees(SignalSide.BUY, qty, exec_px)
                        total_cost = qty * exec_px + comm + stamp
                    if qty <= 0 or total_cost > cash:
                        continue
                    prev_notional = pos.quantity * pos.avg_cost
                    cash -= total_cost
                    pos.quantity += qty
                    if not rl.t_plus_one:
                        pos.available_quantity += qty
                    pos.avg_cost = (prev_notional + total_cost) / pos.quantity
                    pos.last_buy_trade_date = last_local_day[sym]
                    eff_w = _effective_weight(a)
                    reason_txt = pending_reasons.get(sym) or f"组合调仓至 {eff_w * 100:.1f}%"
                    fill = Fill(
                        fill_id=uuid.uuid4().hex[:12],
                        symbol=sym,
                        market=bar_obj.market,
                        side=SignalSide.BUY,
                        quantity=qty,
                        price=exec_px,
                        commission=comm,
                        stamp_duty=stamp,
                        slippage_cost=abs(exec_px - bar_obj.open) * qty,
                        timestamp=bar_obj.timestamp,
                        strategy=strategy_label,
                        reason=reason_txt,
                    )
                    fills.append(fill)
                    asset_trades[sym] += 1
                    asset_fees[sym] += fill.total_fee

                pending_reasons.clear()

            # 1b. Check resting protective stop-loss per symbol (strictly armed before this bar opened)
            for sym, bar_obj in present_bars.items():
                pos = positions[sym]
                if pos.quantity <= 0 or pos.available_quantity <= 0:
                    continue
                stop_info = contexts[sym].get_stop_loss(sym)
                if stop_info is None:
                    continue
                stop_px, stop_reason = stop_info
                if stop_px <= 0.0 or bar_obj.low > stop_px:
                    continue
                if _limit_blocked(sym, bar_obj, SignalSide.SELL):
                    rejected_orders += 1
                    continue
                rl = rules[sym]
                touch_px = min(bar_obj.open, stop_px)
                exec_px = rl.apply_slippage(SignalSide.SELL, touch_px)
                qty = pos.available_quantity
                comm, stamp = rl.calc_fees(SignalSide.SELL, qty, exec_px)
                cash += qty * exec_px - comm - stamp
                pos.quantity -= qty
                pos.available_quantity -= qty
                if pos.quantity == 0:
                    pos.avg_cost = 0.0
                signal_weights[sym] = 0.0
                contexts[sym].clear_stop_loss(sym)
                contexts[sym].mark_stop_triggered(sym, bar_obj.timestamp)
                fill = Fill(
                    fill_id=uuid.uuid4().hex[:12],
                    symbol=sym,
                    market=bar_obj.market,
                    side=SignalSide.SELL,
                    quantity=qty,
                    price=exec_px,
                    commission=comm,
                    stamp_duty=stamp,
                    slippage_cost=abs(exec_px - touch_px) * qty,
                    timestamp=bar_obj.timestamp,
                    strategy=strategy_label,
                    reason=stop_reason,
                )
                fills.append(fill)
                asset_trades[sym] += 1
                asset_fees[sym] += fill.total_fee

            # 2. Mark-to-market & push bars to each asset's StrategyContext
            for sym, bar_obj in present_bars.items():
                positions[sym].last_price = bar_obj.close
                last_close[sym] = bar_obj.close
                contexts[sym].push_bar(bar_obj)

            equity = cash + sum(positions[a.symbol].quantity * last_close[a.symbol] for a in norm_allocs)
            peak_equity = max(peak_equity, equity)
            dd_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0

            # Weighted buy-and-hold benchmark
            bh_ratio = sum(
                a.weight * (last_close[a.symbol] / first_close[a.symbol])
                for a in norm_allocs
                if first_close[a.symbol] > 0
            )
            bh_eq = self.initial_capital * bh_ratio
            equity_curve.append(
                EquityPoint(
                    timestamp=ts,
                    equity=equity,
                    benchmark_equity=bh_eq,
                    drawdown_pct=dd_pct,
                )
            )

            # Track exposures
            if equity > 0:
                step_exp = 0.0
                for a in norm_allocs:
                    w_i = (positions[a.symbol].quantity * last_close[a.symbol]) / equity
                    asset_exposure_sum[a.symbol] += w_i
                    step_exp += w_i
                total_exposure_sum += step_exp

            # 3. Evaluate strategies on bar close (zero look-ahead)
            for sym, bar_obj in present_bars.items():
                if not strategies_by_symbol[sym].accepts_bar_session(bar_obj):
                    continue
                emitted: list[Signal] = strategies_by_symbol[sym].on_bar(bar_obj, contexts[sym])
                if not emitted:
                    continue
                sig = emitted[-1]
                if sig.target_weight is not None:
                    new_w = max(0.0, min(1.0, float(sig.target_weight)))
                else:
                    new_w = 1.0 if sig.side == SignalSide.BUY else 0.0
                if abs(new_w - signal_weights[sym]) > 1e-6:
                    signal_weights[sym] = new_w
                    latest_reasons[sym] = sig.reason
                    pending_reasons[sym] = sig.reason
                    pending_rebalance = True

            # 4. Optional periodic drift rebalance
            if (
                not pending_rebalance
                and self.rebalance_days > 0
                and trading_day_count > 1
                and trading_day_count % self.rebalance_days == 0
                and equity > 0
            ):
                max_drift = max(
                    abs(
                        (positions[a.symbol].quantity * last_close[a.symbol]) / equity
                        - _effective_weight(a) * self.position_pct
                    )
                    for a in norm_allocs
                )
                if max_drift >= self.rebalance_drift_threshold:
                    for a in norm_allocs:
                        pending_reasons.setdefault(
                            a.symbol,
                            f"周期再平衡(每{self.rebalance_days}日) → 目标 {_effective_weight(a) * 100:.1f}%",
                        )
                    pending_rebalance = True

        portfolio_symbol = " + ".join(f"{a.symbol}({a.weight * 100:.0f}%)" for a in norm_allocs)
        bt_res = compute_metrics(
            symbol=portfolio_symbol,
            market=primary_market,
            period=period,
            strategy_name=strategy_label,
            initial_capital=self.initial_capital,
            equity_curve=equity_curve,
            fills=fills,
            rejected_orders=rejected_orders,
            position_pct=self.position_pct,
            cash_yield_annual=self.cash_yield_annual,
        )

        n_steps = max(len(timeline), 1)
        final_eq = equity_curve[-1].equity if equity_curve else self.initial_capital
        asset_summaries: list[PortfolioAssetSummary] = []
        for a in norm_allocs:
            sym = a.symbol
            pos = positions[sym]
            px = last_close[sym]
            mv = pos.quantity * px
            bh_ret = ((px / first_close[sym]) - 1.0) * 100.0 if first_close[sym] > 0 else 0.0
            eff_target_pct = _effective_weight(a) * 100.0
            asset_summaries.append(
                PortfolioAssetSummary(
                    symbol=sym,
                    market=Market.from_symbol(sym).value,
                    allocation_weight=round(a.weight, 4),
                    bars_count=len(bars_by_symbol[sym]),
                    trades=asset_trades[sym],
                    total_fees=round(asset_fees[sym], 2),
                    buy_hold_return_pct=round(bh_ret, 2),
                    avg_exposure_pct=round((asset_exposure_sum[sym] / n_steps) * 100.0, 1),
                    final_quantity=pos.quantity,
                    final_price=round(px, 4),
                    final_market_value=round(mv, 2),
                    final_weight_pct=round((mv / final_eq * 100.0) if final_eq > 0 else 0.0, 1),
                    latest_signal_weight=round(signal_weights[sym], 4),
                    latest_target_portfolio_pct=round(eff_target_pct, 1),
                    latest_reason=latest_reasons[sym],
                )
            )

        ind_by_sym: dict[str, dict[str, list[tuple[datetime, float]]]] = {}
        panes_by_sym: dict[str, dict[str, str]] = {}
        if record_indicators:
            for a in norm_allocs:
                s_map = contexts[a.symbol].get_indicator_series()
                ind_by_sym[a.symbol] = s_map
                panes_by_sym[a.symbol] = {
                    k: strategies_by_symbol[a.symbol].indicator_pane(k) for k in s_map
                }

        return PortfolioBacktestResult(
            backtest=bt_res,
            allocations=norm_allocs,
            asset_summaries=asset_summaries,
            avg_total_exposure_pct=round((total_exposure_sum / n_steps) * 100.0, 1),
            final_cash=round(cash, 2),
            final_cash_pct=round((cash / final_eq * 100.0) if final_eq > 0 else 100.0, 1),
            rebalance_days=self.rebalance_days,
            rebalance_drift_threshold=self.rebalance_drift_threshold,
            position_pct=self.position_pct,
            cash_yield_annual=self.cash_yield_annual,
            indicators_by_symbol=ind_by_sym,
            indicator_panes_by_symbol=panes_by_sym,
        )
