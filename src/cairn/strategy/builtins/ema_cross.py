"""EMA fast/slow crossover strategy with optional volume filter."""

from __future__ import annotations

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, calc_ema_series, calc_sma


class EmaCrossStrategy(BaseStrategy):
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        fast_p = int(self.params.get("fast_period", 9))
        slow_p = int(self.params.get("slow_period", 21))
        vol_p = int(self.params.get("vol_ma_period", 20))
        min_vol_ratio = float(self.params.get("min_vol_ratio", 0.0))

        need = max(slow_p + 2, vol_p + 1)
        closes = ctx.closes(bar.symbol, need + 20)
        if len(closes) < slow_p + 2:
            return []

        fast_series = calc_ema_series(closes, fast_p)
        slow_series = calc_ema_series(closes, slow_p)
        prev_diff = fast_series[-2] - slow_series[-2]
        curr_diff = fast_series[-1] - slow_series[-1]

        vols = [float(v) for v in ctx.volumes(bar.symbol, vol_p)]
        vol_ma = calc_sma(vols, vol_p) or 0.0
        vol_ratio = (bar.volume / vol_ma) if vol_ma > 0 else 1.0

        indicators = {
            f"ema_{fast_p}": round(fast_series[-1], 4),
            f"ema_{slow_p}": round(slow_series[-1], 4),
            "vol_ratio": round(vol_ratio, 2),
        }

        qty = ctx.position_qty(bar.symbol)
        if prev_diff <= 0 < curr_diff and qty == 0:
            if min_vol_ratio > 0 and vol_ratio < min_vol_ratio:
                return []
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=f"EMA({fast_p})上穿EMA({slow_p})，量比 {vol_ratio:.2f}",
                    indicators=indicators,
                )
            ]

        if prev_diff >= 0 > curr_diff and qty > 0:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"EMA({fast_p})下穿EMA({slow_p})，趋势转弱平仓",
                    indicators=indicators,
                )
            ]

        return []
