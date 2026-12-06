"""VWAP Volume-Weighted Bands + RVOL mean-reversion & institutional absorption strategy."""

from __future__ import annotations

import math
from typing import Any, ClassVar

from cairn.core.models import MARKET_TIMEZONES, Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_rvol


class VwapReversionStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "VWAP 量价通道回归"
    DESCRIPTION: ClassVar[str] = (
        "机构级量价基准策略：基于成交量加权均价（VWAP）与标准差通道，"
        "价格下探下轨且放量承接（RVOL）时低吸，回归中上轨止盈或超跌止损。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("band_std", "通道标准差倍数", "float", 2.0, 0.8, 4.0, 0.1, "入场触发的 VWAP 下轨标准差倍数"),
        StrategyParamSpec("exit_std", "止盈偏离倍数", "float", 0.5, -0.5, 3.0, 0.1, "回归至 VWAP + exit_std*σ 时止盈"),
        StrategyParamSpec("vol_ma_period", "量均线周期", "int", 20, 5, 120, 1, "计算相对量比 RVOL 的均量窗口"),
        StrategyParamSpec("min_rvol", "最小放量倍数", "float", 1.2, 0.0, 5.0, 0.1, "下轨承接所需的最小量比（0 表示不限）"),
        StrategyParamSpec("min_bars", "日内/滚动最小根数", "int", 10, 3, 60, 1, "VWAP 稳定生效前的最少 K 线数"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        band_std = float(params.get("band_std", 2.0))
        exit_std = float(params.get("exit_std", 0.5))
        min_bars = int(params.get("min_bars", 10))
        return band_std > 0.3 and exit_std > -band_std and min_bars >= 3

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        band_std = float(self.params.get("band_std", 2.0))
        exit_std = float(self.params.get("exit_std", 0.5))
        vol_p = int(self.params.get("vol_ma_period", 20))
        min_rvol = float(self.params.get("min_rvol", 1.2))
        min_bars = int(self.params.get("min_bars", 10))

        # Intraday resets VWAP per exchange trading day (rolling US 21:00–23:59 ET overnight
        # cleanly into next trading date) AND re-anchors at RTH open when transitioning from
        # extended hours into regular trading so institutional RTH VWAP stays unpolluted.
        if bar.period.is_intraday:
            day_key = bar.trading_date_str
            state_key = f"vwap:{self.name}:{bar.symbol}"
            st = ctx.state.get(state_key)
            entering_rth = (
                st is not None
                and st["day"] == day_key
                and bar.is_rth
                and st.get("last_session") != "Intraday"
            )
            if st is None or st["day"] != day_key or entering_rth:
                st = {"day": day_key, "bars": [], "last_session": bar.session}
                ctx.state[state_key] = st
            st["last_session"] = bar.session
            st["bars"].append(bar)
            vwap_window: list[Bar] = st["bars"]
        else:
            vwap_window = ctx.history(bar.symbol, max(min_bars, 20))

        if len(vwap_window) < min_bars:
            return []

        cum_pv = 0.0
        cum_v = 0.0
        for b in vwap_window:
            tp = (b.high + b.low + b.close) / 3.0
            v = float(max(b.volume, 1))
            cum_pv += tp * v
            cum_v += v
        if cum_v <= 0.0:
            return []
        vwap = cum_pv / cum_v

        var_num = 0.0
        for b in vwap_window:
            tp = (b.high + b.low + b.close) / 3.0
            v = float(max(b.volume, 1))
            var_num += v * (tp - vwap) ** 2
        std = math.sqrt(max(var_num / cum_v, 0.0))
        if std <= 1e-9:
            return []

        lower = vwap - band_std * std
        upper = vwap + band_std * std
        exit_line = vwap + exit_std * std
        stop_line = vwap - (band_std + 1.2) * std

        rvol = calc_rvol(ctx.volumes(bar.symbol, vol_p), vol_p)
        indicators = {
            "vwap": round(vwap, 4),
            "vwap_upper": round(upper, 4),
            "vwap_lower": round(lower, 4),
            "rvol": round(rvol, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        qty = ctx.position_qty(bar.symbol)
        bar_range = max(bar.high - bar.low, 1e-9)
        close_pos = (bar.close - bar.low) / bar_range

        # Entry: price pierces/touches lower VWAP band with volume absorption & non-capitulation close
        if (
            qty == 0
            and (bar.low <= lower or bar.close <= lower)
            and rvol >= min_rvol
            and (bar.close >= bar.open or close_pos >= 0.4)
        ):
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=(
                        f"VWAP 放量低吸：触及下轨 {lower:.3f} (VWAP={vwap:.3f})，"
                        f"量比 RVOL={rvol:.2f}，收于K线区间 {close_pos * 100:.0f}%"
                    ),
                    indicators=indicators,
                )
            ]

        # Exit: reversion to target VWAP band or breakdown stop-loss
        if qty > 0:
            if bar.close >= exit_line:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"VWAP 均值回归止盈：收盘 {bar.close:.3f} ≥ 目标位 {exit_line:.3f} (VWAP={vwap:.3f})",
                        indicators=indicators,
                    )
                ]
            if bar.close <= stop_line:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"VWAP 通道跌破止损：收盘 {bar.close:.3f} ≤ 止损位 {stop_line:.3f}",
                        indicators=indicators,
                    )
                ]

        return []
