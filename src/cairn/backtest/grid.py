"""Parameter grid sweep engine for systematic strategy optimization and comparison."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from cairn.backtest.engine import BacktestEngine
from cairn.core.models import Bar, Market, Period
from cairn.strategy import STRATEGY_REGISTRY, create_strategy

SUPPORTED_OBJECTIVES = {
    "sharpe_ratio",
    "total_return_pct",
    "sortino_ratio",
    "calmar_ratio",
    "profit_factor",
    "win_rate_pct",
    "max_drawdown_pct",
}


@dataclass
class GridCellResult:
    params: dict[str, Any]
    x_value: int | float | None
    y_value: int | float | None
    final_equity: float
    total_return_pct: float
    buy_hold_return_pct: float
    annualized_return_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    max_drawdown_pct: float
    win_rate_pct: float
    profit_factor: float
    total_trades: int
    closed_round_trips: int
    total_fees: float
    rejected_orders: int


@dataclass
class GridSearchResult:
    symbol: str
    market: Market
    period: Period
    strategy_type: str
    metric: str
    x_param: str
    x_values: list[int | float]
    y_param: str | None
    y_values: list[int | float]
    bars_count: int
    total_combinations: int
    evaluated_combinations: int
    skipped_combinations: int
    elapsed_ms: float
    cells: list[GridCellResult] = field(default_factory=list)
    best: GridCellResult | None = None


def run_parameter_grid(
    *,
    symbol: str,
    period: Period,
    bars: list[Bar],
    strategy_type: str,
    base_params: dict[str, Any] | None = None,
    x_param: str,
    x_values: list[int | float],
    y_param: str | None = None,
    y_values: list[int | float] | None = None,
    metric: str = "sharpe_ratio",
    initial_capital: float = 100_000.0,
    position_pct: float = 0.995,
    slippage_bps: float = 2.0,
    cash_yield_annual: float = 0.0,
    lot_size: int | None = None,
    max_combinations: int = 200,
    initial_state: dict[str, Any] | None = None,
) -> GridSearchResult:
    """Evaluate a 1D or 2D parameter grid using the unified BacktestEngine."""
    key = strategy_type.lower().strip()
    if key not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy type '{strategy_type}'. Available: {sorted(STRATEGY_REGISTRY)}")
    if metric not in SUPPORTED_OBJECTIVES:
        raise ValueError(f"Unsupported metric '{metric}'. Supported: {sorted(SUPPORTED_OBJECTIVES)}")
    if not x_values:
        raise ValueError("x_values must contain at least one candidate value")

    y_vals = list(y_values) if (y_param and y_values) else []
    eff_y_param = y_param if y_vals else None
    total_combos = len(x_values) * (len(y_vals) if eff_y_param else 1)
    if total_combos > max_combinations:
        raise ValueError(
            f"Grid size {total_combos} exceeds safety limit ({max_combinations}). "
            f"Narrow parameter ranges or increase step size."
        )

    sym = symbol.upper()
    market = Market.from_symbol(sym)
    strat_cls = STRATEGY_REGISTRY[key]
    if not strat_cls.SUPPORTS_GRID:
        raise ValueError(
            f"策略 '{strat_cls.DISPLAY_NAME or key}' 不支持多组参数网格批量扫描，请在回测工作台单独运行。"
        )
    merged_base = {**strat_cls.default_params(), **(base_params or {})}
    engine = BacktestEngine(
        initial_capital=initial_capital,
        position_pct=position_pct,
        slippage_bps=slippage_bps,
        lot_size=lot_size,
        cash_yield_annual=cash_yield_annual,
    )

    t0 = time.perf_counter()
    cells: list[GridCellResult] = []
    skipped = 0

    pairs: list[tuple[int | float, int | float | None]] = []
    if eff_y_param:
        for xv in x_values:
            for yv in y_vals:
                pairs.append((xv, yv))
    else:
        for xv in x_values:
            pairs.append((xv, None))

    for xv, yv in pairs:
        params = dict(merged_base)
        params[x_param] = xv
        if eff_y_param is not None and yv is not None:
            params[eff_y_param] = yv

        if not strat_cls.validate_params(params):
            skipped += 1
            continue

        strategy = create_strategy(key, name=key, params=params)
        res = engine.run(
            sym,
            period,
            bars,
            strategy,
            record_indicators=False,
            initial_state=dict(initial_state) if initial_state else None,
        )
        cells.append(
            GridCellResult(
                params=params,
                x_value=xv,
                y_value=yv,
                final_equity=res.final_equity,
                total_return_pct=res.total_return_pct,
                buy_hold_return_pct=res.buy_hold_return_pct,
                annualized_return_pct=res.annualized_return_pct,
                sharpe_ratio=res.sharpe_ratio,
                sortino_ratio=res.sortino_ratio,
                calmar_ratio=res.calmar_ratio,
                max_drawdown_pct=res.max_drawdown_pct,
                win_rate_pct=res.win_rate_pct,
                profit_factor=res.profit_factor,
                total_trades=res.total_trades,
                closed_round_trips=res.closed_round_trips,
                total_fees=res.total_fees,
                rejected_orders=res.rejected_orders,
            )
        )

    # Sort best-first (lower is better for max_drawdown_pct)
    reverse = metric != "max_drawdown_pct"
    cells.sort(key=lambda c: (getattr(c, metric), c.total_return_pct), reverse=reverse)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return GridSearchResult(
        symbol=sym,
        market=market,
        period=period,
        strategy_type=key,
        metric=metric,
        x_param=x_param,
        x_values=list(x_values),
        y_param=eff_y_param,
        y_values=y_vals,
        bars_count=len(bars),
        total_combinations=total_combos,
        evaluated_combinations=len(cells),
        skipped_combinations=skipped,
        elapsed_ms=elapsed_ms,
        cells=cells,
        best=cells[0] if cells else None,
    )
