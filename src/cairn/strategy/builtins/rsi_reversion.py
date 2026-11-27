"""RSI + Bollinger Band mean-reversion strategy."""

from __future__ import annotations

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, calc_bollinger, calc_rsi


class RsiReversionStrategy(BaseStrategy):
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        rsi_p = int(self.params.get("rsi_period", 14))
        oversold = float(self.params.get("oversold", 30.0))
        overbought = float(self.params.get("overbought", 70.0))
        bb_p = int(self.params.get("bb_period", 20))
        bb_std = float(self.params.get("bb_std", 2.0))

        need = max(rsi_p + 2, bb_p + 1)
        closes = ctx.closes(bar.symbol, need + 30)
        if len(closes) < need:
            return []

        rsi = calc_rsi(closes, rsi_p)
        bb = calc_bollinger(closes, bb_p, bb_std)
        if rsi is None or bb is None:
            return []
        lower, mid, upper = bb

        indicators = {
            f"rsi_{rsi_p}": round(rsi, 2),
            "bb_lower": round(lower, 4),
            "bb_mid": round(mid, 4),
            "bb_upper": round(upper, 4),
        }

        qty = ctx.position_qty(bar.symbol)
        if qty == 0 and rsi <= oversold and bar.close <= lower:
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=f"超卖回归：RSI={rsi:.1f}≤{oversold} 且收盘触及布林下轨 {lower:.3f}",
                    indicators=indicators,
                )
            ]

        if qty > 0 and (rsi >= overbought or bar.close >= upper):
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"回归止盈：RSI={rsi:.1f} 或触及布林上轨 {upper:.3f}",
                    indicators=indicators,
                )
            ]

        return []
