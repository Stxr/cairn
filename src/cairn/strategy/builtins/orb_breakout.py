"""Opening Range Breakout (ORB) intraday strategy across HK / US / CN sessions."""

from __future__ import annotations

from cairn.core.models import Bar, Signal, SignalSide
from cairn.data.storage import MARKET_TIMEZONES
from cairn.strategy.base import BaseStrategy, StrategyContext, calc_sma


class OrbBreakoutStrategy(BaseStrategy):
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        opening_minutes = int(self.params.get("opening_minutes", 15))
        vol_mult = float(self.params.get("vol_multiplier", 1.2))

        tz = MARKET_TIMEZONES[bar.market]
        local_dt = bar.timestamp.astimezone(tz)
        day_key = local_dt.strftime("%Y-%m-%d")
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

        vols = [float(v) for v in ctx.volumes(bar.symbol, 20)]
        vol_ma = calc_sma(vols, min(len(vols), 20)) or 0.0
        vol_ratio = (bar.volume / vol_ma) if vol_ma > 0 else 1.0

        indicators = {
            "orb_high": round(orb["high"], 4),
            "orb_low": round(orb["low"], 4),
            "vol_ratio": round(vol_ratio, 2),
        }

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
