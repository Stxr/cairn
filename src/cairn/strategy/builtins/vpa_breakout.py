"""Volume Price Analysis (VPA) Momentum Breakout: Donchian + OBV + CMF + RVOL."""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import (
    BaseStrategy,
    StrategyContext,
    StrategyParamSpec,
    calc_cmf,
    calc_ema_series,
    calc_obv_series,
    calc_rvol,
)


class VpaBreakoutStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "VPA 量价动能突破"
    DESCRIPTION: ClassVar[str] = (
        "量价齐升趋势策略：结合 Donchian 价格突破、RVOL 放量确认、CMF 蔡金资金流净流入与 OBV 能量潮趋势，"
        "过滤假突破；跌破追踪下轨或出现放量滞涨/资金派发背离时离场。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("breakout_period", "突破通道周期", "int", 20, 5, 120, 1, "Donchian 突破高点回看 K 线数"),
        StrategyParamSpec("exit_period", "止损通道周期", "int", 10, 3, 80, 1, "追踪离场低点回看 K 线数（须小于突破周期）"),
        StrategyParamSpec("cmf_period", "资金流周期", "int", 20, 5, 80, 1, "CMF 与 OBV 均线计算窗口"),
        StrategyParamSpec("min_cmf", "最小 CMF 资金流", "float", 0.05, -0.2, 0.6, 0.02, "突破时要求的最小蔡金资金流（>0 表示买盘主导）"),
        StrategyParamSpec("min_rvol", "突破最小量比", "float", 1.3, 0.5, 5.0, 0.1, "确认真突破的相对成交量倍数"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        bp = int(params.get("breakout_period", 20))
        ep = int(params.get("exit_period", 10))
        cmf_p = int(params.get("cmf_period", 20))
        return bp > ep >= 3 and cmf_p >= 5

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        bp = int(self.params.get("breakout_period", 20))
        ep = int(self.params.get("exit_period", 10))
        cmf_p = int(self.params.get("cmf_period", 20))
        min_cmf = float(self.params.get("min_cmf", 0.05))
        min_rvol = float(self.params.get("min_rvol", 1.3))

        need = max(bp, ep, cmf_p, 20) + 5
        bars = ctx.history(bar.symbol, need + 20)
        if len(bars) < max(bp, ep, cmf_p) + 2:
            return []

        prev_bars = bars[:-1]
        dc_high = max(b.high for b in prev_bars[-bp:])
        dc_low = min(b.low for b in prev_bars[-ep:])

        cmf = calc_cmf(bars, cmf_p)
        if cmf is None:
            return []
        rvol = calc_rvol([b.volume for b in bars], 20)
        obv = calc_obv_series(bars)
        obv_ema = calc_ema_series(obv, cmf_p)
        obv_bullish = bool(obv and obv_ema and obv[-1] > obv_ema[-1])

        indicators = {
            "dc_high": round(dc_high, 4),
            "dc_low": round(dc_low, 4),
            "cmf": round(cmf, 3),
            "rvol": round(rvol, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        qty = ctx.position_qty(bar.symbol)
        bar_range = max(bar.high - bar.low, 1e-9)
        close_pos = (bar.close - bar.low) / bar_range

        # Entry: Price breakout + RVOL surge + positive CMF + OBV trend up
        if (
            qty == 0
            and bar.close > dc_high
            and rvol >= min_rvol
            and cmf >= min_cmf
            and obv_bullish
        ):
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=(
                        f"VPA 量价齐升突破 {bp} 周期高点 {dc_high:.3f}，"
                        f"RVOL={rvol:.2f}，CMF={cmf:+.2f}，OBV 趋势向上"
                    ),
                    indicators=indicators,
                )
            ]

        if qty > 0:
            # Exit 1: Trailing Donchian channel breakdown
            if bar.close < dc_low:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"跌破 {ep} 周期追踪下轨 {dc_low:.3f} 离场 (CMF={cmf:+.2f})",
                        indicators=indicators,
                    )
                ]
            # Exit 2: Wyckoff effort-without-result (high volume weak close / distribution)
            if (
                rvol >= max(min_rvol * 1.35, 1.8)
                and bar.close < bar.open
                and close_pos <= 0.35
                and cmf < 0.0
            ):
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=(
                            f"VPA 放量派发/滞涨离场：RVOL={rvol:.2f} 收于区间低位 ({close_pos * 100:.0f}%)，"
                            f"CMF={cmf:+.2f}"
                        ),
                        indicators=indicators,
                    )
                ]
            # Exit 3: Sustained money-flow outflow + OBV turning bearish
            if cmf <= -max(abs(min_cmf) * 1.5, 0.12) and not obv_bullish:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"量价资金流转弱离场：CMF={cmf:+.2f} 且 OBV 跌破均线",
                        indicators=indicators,
                    )
                ]

        return []
