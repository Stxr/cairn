"""Money Flow Index (MFI, volume-weighted RSI) + EMA Trend Resonance strategy."""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import (
    BaseStrategy,
    StrategyContext,
    StrategyParamSpec,
    calc_ema_series,
    calc_mfi,
    calc_rvol,
)


class MfiFlowStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "MFI 资金流量共振"
    DESCRIPTION: ClassVar[str] = (
        "量价版 RSI 策略：利用成交量加权的资金流量指标（MFI）识别资金超卖回流与超买派发，"
        "结合 EMA 趋势线与 RVOL 量比过滤逆势噪音。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("mfi_period", "MFI 周期", "int", 14, 4, 60, 1, "资金流量指标回看窗口"),
        StrategyParamSpec("oversold", "超卖阈值", "float", 25.0, 5.0, 45.0, 1.0, "MFI 低于该值进入资金超卖区"),
        StrategyParamSpec("overbought", "超买阈值", "float", 78.0, 55.0, 95.0, 1.0, "MFI 高于该值触发止盈"),
        StrategyParamSpec("trend_ema", "趋势 EMA 周期", "int", 30, 10, 200, 1, "大趋势过滤均线"),
        StrategyParamSpec("min_rvol", "最小量比确认", "float", 1.0, 0.0, 4.0, 0.1, "入场所需最小量比"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        oversold = float(params.get("oversold", 25.0))
        overbought = float(params.get("overbought", 78.0))
        mfi_p = int(params.get("mfi_period", 14))
        trend_p = int(params.get("trend_ema", 30))
        return 0 < oversold < overbought < 100 and mfi_p >= 4 and trend_p >= 5

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        mfi_p = int(self.params.get("mfi_period", 14))
        oversold = float(self.params.get("oversold", 25.0))
        overbought = float(self.params.get("overbought", 78.0))
        trend_p = int(self.params.get("trend_ema", 30))
        min_rvol = float(self.params.get("min_rvol", 1.0))

        need = max(mfi_p + 3, trend_p + 2, 22)
        bars = ctx.history(bar.symbol, need + 20)
        if len(bars) < need:
            return []

        mfi = calc_mfi(bars, mfi_p)
        prev_mfi = calc_mfi(bars[:-1], mfi_p)
        if mfi is None or prev_mfi is None:
            return []

        closes = [b.close for b in bars]
        ema_series = calc_ema_series(closes, trend_p)
        trend_val = ema_series[-1]
        rvol = calc_rvol([b.volume for b in bars], 20)

        indicators = {
            f"ema_{trend_p}": round(trend_val, 4),
            f"mfi_{mfi_p}": round(mfi, 2),
            "rvol": round(rvol, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        qty = ctx.position_qty(bar.symbol)
        # Entry: MFI oversold rebound or deep oversold with bullish candle & volume confirmation
        oversold_rebound = (prev_mfi <= oversold and mfi > prev_mfi) or (
            mfi <= oversold and bar.close >= bar.open
        )
        near_trend = bar.close >= trend_val * 0.985 or (mfi <= oversold * 0.8 and bar.close > bar.open)

        if qty == 0 and oversold_rebound and near_trend and rvol >= min_rvol:
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=(
                        f"MFI({mfi_p}) 量价资金超卖回流：{prev_mfi:.1f}→{mfi:.1f}，"
                        f"EMA({trend_p})={trend_val:.3f}，RVOL={rvol:.2f}"
                    ),
                    indicators=indicators,
                )
            ]

        if qty > 0:
            if mfi >= overbought:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"MFI({mfi_p}) 资金过热止盈：{mfi:.1f} ≥ {overbought}",
                        indicators=indicators,
                    )
                ]
            if bar.close < trend_val * 0.992 and mfi < 45.0 and rvol >= max(min_rvol, 1.0):
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"放量跌破趋势均线 EMA({trend_p})={trend_val:.3f} 且 MFI={mfi:.1f} 转弱止损",
                        indicators=indicators,
                    )
                ]

        return []
