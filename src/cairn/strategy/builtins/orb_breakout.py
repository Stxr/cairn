"""Opening Range Breakout (ORB) intraday strategy across HK / US / CN sessions."""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import MARKET_TIMEZONES, Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_sma


class OrbBreakoutStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "ORB 开盘区间突破"
    DESCRIPTION: ClassVar[str] = "锁定每日常规盘开盘前 N 根 K 线高低点，放量突破高点买入、跌破低点止损。"
    ALLOWED_SESSIONS: ClassVar[frozenset[str] | None] = frozenset({"Intraday"})
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("opening_minutes", "开盘观察 K 线数", "int", 15, 3, 90, 1, "用于确立开盘高低区间的 K 线根数"),
        StrategyParamSpec("vol_multiplier", "突破量比倍数", "float", 1.2, 0.0, 5.0, 0.1, "突破时成交量相对 20 均量的倍数"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        return int(params.get("opening_minutes", 15)) >= 1

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        # ORB anchors strictly to official regular-session open (never 00:00 ET thin overnight)
        if bar.period.is_intraday and not bar.is_rth:
            return []

        opening_minutes = int(self.params.get("opening_minutes", 15))
        vol_mult = float(self.params.get("vol_multiplier", 1.2))

        day_key = bar.trading_date_str
        state_key = f"orb:{self.name}:{bar.symbol}"
        orb = ctx.state.get(state_key)

        if orb is None or orb["day"] != day_key:
            orb = {
                "day": day_key,
                "bars_seen": 0,
                "high": bar.high,
                "low": bar.low,
                "locked": False,
                "triggered_today": False,
            }
            ctx.state[state_key] = orb

        orb["bars_seen"] += 1
        if orb["bars_seen"] <= opening_minutes:
            orb["high"] = max(orb["high"], bar.high)
            orb["low"] = min(orb["low"], bar.low)
            if orb["bars_seen"] == opening_minutes:
                orb["locked"] = True
            return []

        if not orb["locked"]:
            return []

        rth_vols = [float(b.volume) for b in ctx.history(bar.symbol, 80) if b.is_rth][-20:]
        vol_ma = calc_sma(rth_vols, min(len(rth_vols), 20)) or 0.0
        vol_ratio = (bar.volume / vol_ma) if vol_ma > 0 else 1.0

        indicators = {
            "orb_high": round(orb["high"], 4),
            "orb_low": round(orb["low"], 4),
            "vol_ratio": round(vol_ratio, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        qty = ctx.position_qty(bar.symbol)
        if qty == 0 and not orb["triggered_today"] and bar.close > orb["high"] and vol_ratio >= vol_mult:
            orb["triggered_today"] = True
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    reason=f"突破开盘{opening_minutes}m高点 {orb['high']:.3f}，量比 {vol_ratio:.2f}",
                    indicators=indicators,
                )
            ]

        if qty > 0 and bar.close < orb["low"]:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"跌破开盘{opening_minutes}m低点 {orb['low']:.3f} 止损",
                    indicators=indicators,
                )
            ]

        return []
