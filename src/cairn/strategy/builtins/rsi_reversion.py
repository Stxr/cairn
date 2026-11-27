"""RSI + Bollinger Band mean-reversion strategy."""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_bollinger, calc_rsi


class RsiReversionStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "RSI + 布林带均值回归"
    DESCRIPTION: ClassVar[str] = "RSI 超卖且价格触及布林下轨时低吸，RSI 超买或触及布林上轨止盈。"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("rsi_period", "RSI 周期", "int", 14, 3, 60, 1, "相对强弱指标窗口"),
        StrategyParamSpec("oversold", "超卖阈值", "float", 30.0, 5.0, 49.0, 1.0, "低于该值触发买入过滤"),
        StrategyParamSpec("overbought", "超买阈值", "float", 70.0, 51.0, 95.0, 1.0, "高于该值触发平仓"),
        StrategyParamSpec("bb_period", "布林周期", "int", 20, 5, 120, 1, "布林带中轨均线窗口"),
        StrategyParamSpec("bb_std", "布林倍数", "float", 2.0, 0.5, 4.0, 0.1, "标准差通道宽度"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        oversold = float(params.get("oversold", 30.0))
        overbought = float(params.get("overbought", 70.0))
        return 0 < oversold < overbought < 100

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
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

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
