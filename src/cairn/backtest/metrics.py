"""Backtest performance metrics calculation and standalone HTML report generator."""

from __future__ import annotations

import html
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from cairn.core.models import Fill, Market, Period, SignalSide, resolve_trading_date_str


@dataclass
class EquityPoint:
    timestamp: datetime
    equity: float
    benchmark_equity: float
    drawdown_pct: float


@dataclass
class RoundTrip:
    entry_ts: datetime
    exit_ts: datetime
    entry_price: float
    exit_price: float
    quantity: int
    pnl: float
    return_pct: float
    holding_minutes: float
    fees: float
    entry_reason: str = ""
    exit_reason: str = ""


@dataclass
class DailyReturn:
    date: str
    equity: float
    return_pct: float


@dataclass
class BacktestResult:
    symbol: str
    market: Market
    period: Period
    strategy_name: str
    initial_capital: float
    final_equity: float
    total_return_pct: float
    buy_hold_return_pct: float
    annualized_return_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    max_drawdown_pct: float
    total_trades: int
    closed_round_trips: int
    win_rate_pct: float
    profit_factor: float
    total_fees: float
    bars_count: int
    start_ts: datetime | None
    end_ts: datetime | None
    fills: list[Fill] = field(default_factory=list)
    equity_curve: list[EquityPoint] = field(default_factory=list)
    rejected_orders: int = 0
    calmar_ratio: float = 0.0
    total_commission: float = 0.0
    total_stamp_duty: float = 0.0
    total_slippage: float = 0.0
    round_trips: list[RoundTrip] = field(default_factory=list)
    daily_returns: list[DailyReturn] = field(default_factory=list)
    indicator_series: dict[str, list[tuple[datetime, float]]] = field(default_factory=dict)
    indicator_panes: dict[str, str] = field(default_factory=dict)
    position_pct: float = 0.995
    cash_yield_annual: float = 0.0


def compute_metrics(
    *,
    symbol: str,
    market: Market,
    period: Period,
    strategy_name: str,
    initial_capital: float,
    equity_curve: list[EquityPoint],
    fills: list[Fill],
    rejected_orders: int = 0,
    indicator_series: dict[str, list[tuple[datetime, float]]] | None = None,
    indicator_panes: dict[str, str] | None = None,
    position_pct: float = 0.995,
    cash_yield_annual: float = 0.0,
) -> BacktestResult:
    total_comm = sum(f.commission for f in fills)
    total_stamp = sum(f.stamp_duty for f in fills)
    total_slip = sum(f.slippage_cost for f in fills)
    if not equity_curve:
        return BacktestResult(
            symbol=symbol,
            market=market,
            period=period,
            strategy_name=strategy_name,
            initial_capital=initial_capital,
            final_equity=initial_capital,
            total_return_pct=0.0,
            buy_hold_return_pct=0.0,
            annualized_return_pct=0.0,
            sharpe_ratio=0.0,
            sortino_ratio=0.0,
            max_drawdown_pct=0.0,
            total_trades=len(fills),
            closed_round_trips=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            total_fees=round(total_comm + total_stamp, 2),
            bars_count=0,
            start_ts=None,
            end_ts=None,
            fills=fills,
            equity_curve=[],
            rejected_orders=rejected_orders,
            calmar_ratio=0.0,
            total_commission=round(total_comm, 2),
            total_stamp_duty=round(total_stamp, 2),
            total_slippage=round(total_slip, 2),
            round_trips=[],
            daily_returns=[],
            indicator_series=indicator_series or {},
            indicator_panes=indicator_panes or {},
            position_pct=position_pct,
            cash_yield_annual=cash_yield_annual,
        )

    final_eq = equity_curve[-1].equity
    total_ret = (final_eq / initial_capital - 1.0) * 100.0
    bh_ret = (equity_curve[-1].benchmark_equity / initial_capital - 1.0) * 100.0
    max_dd = max((p.drawdown_pct for p in equity_curve), default=0.0)

    # Aggregate equity by exchange trading date (rolls US 21:00–23:59 ET overnight into next trade date)
    daily_eq: dict[str, float] = {}
    for pt in equity_curve:
        daily_eq[resolve_trading_date_str(pt.timestamp, market)] = pt.equity
    daily_items = list(daily_eq.items())
    daily_vals = [v for _, v in daily_items]
    daily_rets = [
        (daily_vals[i] / daily_vals[i - 1] - 1.0)
        for i in range(1, len(daily_vals))
        if daily_vals[i - 1] > 0
    ]
    daily_return_rows: list[DailyReturn] = []
    for idx, (day_str, eq_val) in enumerate(daily_items):
        prev_eq = initial_capital if idx == 0 else daily_items[idx - 1][1]
        ret_pct = ((eq_val / prev_eq - 1.0) * 100.0) if prev_eq > 0 else 0.0
        daily_return_rows.append(
            DailyReturn(date=day_str, equity=round(eq_val, 2), return_pct=round(ret_pct, 3))
        )

    sharpe = 0.0
    sortino = 0.0
    if len(daily_rets) >= 2:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        if std_r > 1e-12:
            sharpe = (mean_r / std_r) * math.sqrt(252.0)
        downside = [min(0.0, r) for r in daily_rets]
        down_var = sum(d * d for d in downside) / len(downside)
        down_std = math.sqrt(down_var)
        if down_std > 1e-12:
            sortino = (mean_r / down_std) * math.sqrt(252.0)

    days_span = max((equity_curve[-1].timestamp - equity_curve[0].timestamp).total_seconds() / 86400.0, 1.0)
    ann_ret = ((final_eq / initial_capital) ** (365.0 / days_span) - 1.0) * 100.0 if final_eq > 0 else -100.0
    calmar = (ann_ret / max_dd) if max_dd > 1e-9 else 0.0

    # Round-trip PnL via per-symbol FIFO buy/sell pairing (works for single-symbol & multi-asset portfolios)
    round_trips: list[RoundTrip] = []
    open_lots_by_sym: dict[str, list[dict[str, object]]] = {}
    for f in fills:
        lots = open_lots_by_sym.setdefault(f.symbol.upper(), [])
        if f.side == SignalSide.BUY and f.quantity > 0:
            lots.append(
                {
                    "qty": f.quantity,
                    "price": f.price,
                    "fee_per_share": f.total_fee / f.quantity,
                    "ts": f.timestamp,
                    "reason": f.reason,
                }
            )
        elif f.side == SignalSide.SELL and f.quantity > 0 and lots:
            rem_sell = f.quantity
            exit_fee_per_share = f.total_fee / f.quantity
            while rem_sell > 0 and lots:
                lot = lots[0]
                lot_qty = int(lot["qty"])  # type: ignore[arg-type]
                matched = min(rem_sell, lot_qty)
                entry_price = float(lot["price"])  # type: ignore[arg-type]
                entry_fee = float(lot["fee_per_share"]) * matched  # type: ignore[arg-type]
                exit_fee = exit_fee_per_share * matched
                entry_cost = matched * entry_price + entry_fee
                proceeds = matched * f.price - exit_fee
                pnl = proceeds - entry_cost
                ret_pct = (pnl / entry_cost * 100.0) if entry_cost > 0 else 0.0
                entry_ts: datetime = lot["ts"]  # type: ignore[assignment]
                hold_min = max((f.timestamp - entry_ts).total_seconds() / 60.0, 0.0)
                round_trips.append(
                    RoundTrip(
                        entry_ts=entry_ts,
                        exit_ts=f.timestamp,
                        entry_price=round(entry_price, 4),
                        exit_price=round(f.price, 4),
                        quantity=matched,
                        pnl=round(pnl, 2),
                        return_pct=round(ret_pct, 3),
                        holding_minutes=round(hold_min, 1),
                        fees=round(entry_fee + exit_fee, 2),
                        entry_reason=str(lot["reason"]),
                        exit_reason=f.reason,
                    )
                )
                rem_sell -= matched
                if matched >= lot_qty:
                    lots.pop(0)
                else:
                    lot["qty"] = lot_qty - matched

    round_trip_pnls = [rt.pnl for rt in round_trips]
    wins = [p for p in round_trip_pnls if p > 0]
    losses = [p for p in round_trip_pnls if p < 0]
    win_rate = (len(wins) / len(round_trip_pnls) * 100.0) if round_trip_pnls else 0.0
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
    if math.isinf(profit_factor):
        profit_factor = 99.99

    return BacktestResult(
        symbol=symbol,
        market=market,
        period=period,
        strategy_name=strategy_name,
        initial_capital=initial_capital,
        final_equity=round(final_eq, 2),
        total_return_pct=round(total_ret, 2),
        buy_hold_return_pct=round(bh_ret, 2),
        annualized_return_pct=round(ann_ret, 2),
        sharpe_ratio=round(sharpe, 2),
        sortino_ratio=round(sortino, 2),
        max_drawdown_pct=round(max_dd, 2),
        total_trades=len(fills),
        closed_round_trips=len(round_trips),
        win_rate_pct=round(win_rate, 2),
        profit_factor=round(profit_factor, 2),
        total_fees=round(total_comm + total_stamp, 2),
        bars_count=len(equity_curve),
        start_ts=equity_curve[0].timestamp,
        end_ts=equity_curve[-1].timestamp,
        fills=fills,
        equity_curve=equity_curve,
        rejected_orders=rejected_orders,
        calmar_ratio=round(calmar, 2),
        total_commission=round(total_comm, 2),
        total_stamp_duty=round(total_stamp, 2),
        total_slippage=round(total_slip, 2),
        round_trips=round_trips,
        daily_returns=daily_return_rows,
        indicator_series=indicator_series or {},
        indicator_panes=indicator_panes or {},
        position_pct=position_pct,
        cash_yield_annual=cash_yield_annual,
    )


def _svg_polyline(values: list[float], width: int, height: int, stroke: str, min_v: float, max_v: float) -> str:
    if len(values) < 2:
        return ""
    span = max(max_v - min_v, 1e-9)
    step_x = width / max(len(values) - 1, 1)
    # Downsample to <= 300 points for crisp, lightweight SVG
    stride = max(len(values) // 300, 1)
    pts: list[str] = []
    for idx in range(0, len(values), stride):
        x = idx * step_x
        y = height - ((values[idx] - min_v) / span) * (height - 20) - 10
        pts.append(f"{x:.1f},{y:.1f}")
    if (len(values) - 1) % stride != 0:
        x = (len(values) - 1) * step_x
        y = height - ((values[-1] - min_v) / span) * (height - 20) - 10
        pts.append(f"{x:.1f},{y:.1f}")
    return f'<polyline fill="none" stroke="{stroke}" stroke-width="2" points="{" ".join(pts)}" />'


def render_html_report(results: list[BacktestResult], output_path: Path) -> Path:
    """Render a zero-dependency standalone HTML report with SVG equity curves and trade logs."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sections: list[str] = []
    for r in results:
        eqs = [p.equity for p in r.equity_curve]
        bhs = [p.benchmark_equity for p in r.equity_curve]
        all_vals = eqs + bhs if eqs else [r.initial_capital]
        min_v, max_v = min(all_vals), max(all_vals)
        svg_eq = _svg_polyline(eqs, 820, 220, "#2563eb", min_v, max_v)
        svg_bh = _svg_polyline(bhs, 820, 220, "#94a3b8", min_v, max_v)

        fill_rows = "\n".join(
            f"<tr><td>{f.timestamp.strftime('%Y-%m-%d %H:%M UTC')}</td>"
            f"<td class='{f.side.value.lower()}'>{f.side.value}</td>"
            f"<td>{f.quantity:,}</td><td>{f.price:.4f}</td>"
            f"<td>{f.total_fee:.2f}</td><td>{html.escape(f.reason)}</td></tr>"
            for f in r.fills[:200]
        )
        sections.append(
            f"""
            <section class="card">
              <h2>{html.escape(r.symbol)} <span class="badge">{r.market.value} · {r.period.value} · {html.escape(r.strategy_name)}</span></h2>
              <div class="grid">
                <div class="kpi"><span>策略收益</span><strong class="{'pos' if r.total_return_pct >= 0 else 'neg'}">{r.total_return_pct:+.2f}%</strong></div>
                <div class="kpi"><span>买入持有</span><strong>{r.buy_hold_return_pct:+.2f}%</strong></div>
                <div class="kpi"><span>夏普比率</span><strong>{r.sharpe_ratio:.2f}</strong></div>
                <div class="kpi"><span>最大回撤</span><strong class="neg">-{r.max_drawdown_pct:.2f}%</strong></div>
                <div class="kpi"><span>胜率 / 完整笔数</span><strong>{r.win_rate_pct:.1f}% ({r.closed_round_trips})</strong></div>
                <div class="kpi"><span>总费用 / K线数</span><strong>{r.total_fees:.2f} ({r.bars_count:,})</strong></div>
              </div>
              <div class="chart-wrap">
                <svg viewBox="0 0 820 220" width="100%" height="220">
                  <rect x="0" y="0" width="820" height="220" fill="#f8fafc" rx="8" />
                  {svg_bh}
                  {svg_eq}
                </svg>
                <div class="legend"><span style="color:#2563eb">■ 策略净值 ({r.final_equity:,.2f})</span> &nbsp;&nbsp; <span style="color:#94a3b8">■ 买入持有基准</span></div>
              </div>
              <details>
                <summary>成交记录（展示前 {min(len(r.fills), 200)} / {len(r.fills)} 笔，拒单 {r.rejected_orders} 次）</summary>
                <table>
                  <thead><tr><th>时间</th><th>方向</th><th>股数</th><th>成交价</th><th>费用</th><th>原因</th></tr></thead>
                  <tbody>{fill_rows or '<tr><td colspan="6">无成交</td></tr>'}</tbody>
                </table>
              </details>
            </section>
            """
        )

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Cairn 量化回测报告</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px auto; max-width: 960px; color: #0f172a; background: #f1f5f9; }}
    h1 {{ font-size: 24px; margin-bottom: 16px; }}
    .card {{ background: #fff; border-radius: 12px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(15,23,42,.08); }}
    .badge {{ font-size: 12px; font-weight: 500; background: #e2e8f0; color: #334155; padding: 3px 8px; border-radius: 999px; margin-left: 8px; }}
    .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin: 14px 0; }}
    .kpi {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; }}
    .kpi span {{ display: block; font-size: 12px; color: #64748b; }}
    .kpi strong {{ font-size: 18px; }}
    .pos {{ color: #16a34a; }}
    .neg {{ color: #dc2626; }}
    .buy {{ color: #16a34a; font-weight: 600; }}
    .sell {{ color: #dc2626; font-weight: 600; }}
    .legend {{ font-size: 12px; margin-top: 4px; color: #475569; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 12px; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 6px 8px; text-align: left; }}
    th {{ background: #f8fafc; }}
  </style>
</head>
<body>
  <h1>Cairn（叠石量化）回测报告</h1>
  {''.join(sections)}
</body>
</html>
"""
    output_path.write_text(doc, encoding="utf-8")
    return output_path
