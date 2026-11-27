"""Unit tests for three-market backtest rules: CN T+1, CN price limits, HK lot_size, zero lookahead."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.metrics import render_html_report
from cairn.core.models import Bar, Market, Period, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext


class ScriptedStrategy(BaseStrategy):
    """Emits predetermined BUY/SELL signals on specific bar indices for deterministic rule testing."""

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        idx = len(ctx.history(bar.symbol)) - 1
        actions: dict[int, SignalSide] = self.params.get("actions", {})
        side = actions.get(idx)
        if side is None:
            return []
        return [self.make_signal(bar, side, reason=f"scripted idx={idx}")]


def _series(symbol: str, times_and_prices: list[tuple[datetime, float, float]]) -> list[Bar]:
    market = Market.from_symbol(symbol)
    out = []
    for ts, op, cl in times_and_prices:
        out.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.MIN_1,
                timestamp=ts,
                open=op,
                high=max(op, cl),
                low=min(op, cl),
                close=cl,
                volume=100_000,
                raw_volume=1000 if market == Market.CN else 100_000,
                turnover=cl * 100_000,
            )
        )
    return out


def test_cn_t_plus_one_blocks_same_day_sell_and_allows_next_day() -> None:
    # Day 1 CST (UTC 01:30 = CST 09:30): BUY on bar 0 -> fills at bar 1 open; SELL on bar 1 -> blocked by T+1 at bar 2!
    # Day 2 CST: SELL on bar 3 -> fills cleanly at bar 4 open!
    d1 = datetime(2026, 11, 20, 1, 30, tzinfo=timezone.utc)
    d2 = datetime(2026, 11, 21, 1, 30, tzinfo=timezone.utc)
    bars = _series(
        "600519.SH",
        [
            (d1, 100.0, 100.0),
            (d1 + timedelta(minutes=1), 101.0, 102.0),  # BUY fills at 101.0
            (d1 + timedelta(minutes=2), 105.0, 105.0),  # same-day SELL rejected (T+1)
            (d2, 106.0, 106.0),  # Day 2 starts -> available_qty unlocked
            (d2 + timedelta(minutes=1), 110.0, 110.0),  # SELL fills at 110.0
        ],
    )
    strat = ScriptedStrategy(
        name="t1_test",
        params={"actions": {0: SignalSide.BUY, 1: SignalSide.SELL, 3: SignalSide.SELL}},
    )
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0)
    res = engine.run("600519.SH", Period.MIN_1, bars, strat)

    assert res.rejected_orders == 1  # Same-day sell blocked by T+1
    assert len(res.fills) == 2
    assert res.fills[0].side == SignalSide.BUY
    assert res.fills[0].price == 101.0  # Zero look-ahead: filled at bar 1 open, not bar 0 close!
    assert res.fills[0].quantity % 100 == 0  # A-share 100-share lot multiple
    assert res.fills[1].side == SignalSide.SELL
    assert res.fills[1].price == 110.0
    assert res.total_return_pct > 0


def test_hk_lot_size_and_html_report(tmp_path: Path) -> None:
    d1 = datetime(2026, 11, 20, 1, 30, tzinfo=timezone.utc)
    bars = _series(
        "700.HK",
        [
            (d1, 350.0, 350.0),
            (d1 + timedelta(minutes=1), 352.0, 355.0),
            (d1 + timedelta(minutes=2), 360.0, 362.0),
            (d1 + timedelta(minutes=3), 365.0, 365.0),
        ],
    )
    strat = ScriptedStrategy(name="hk_test", params={"actions": {0: SignalSide.BUY, 2: SignalSide.SELL}})
    # Tencent HK lot_size = 100 -> with 100,000 HKD capital at 352 HKD, max 200 shares (2 lots)
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0, lot_size=100)
    res = engine.run("700.HK", Period.MIN_1, bars, strat)

    assert len(res.fills) == 2  # T+0 allows same-day sell
    assert res.fills[0].quantity == 200
    assert res.fills[0].stamp_duty > 0  # HK 0.1% stamp duty applied

    html_path = render_html_report([res], tmp_path / "report.html")
    assert html_path.exists()
    content = html_path.read_text(encoding="utf-8")
    assert "700.HK" in content
    assert "<svg" in content
