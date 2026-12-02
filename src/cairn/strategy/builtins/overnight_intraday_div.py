"""Overnight-vs-Intraday Divergence Short-Term Swing Strategy.

目标研究标的与周期（实证结论）：
- 适用周期：日线（day）。
- 目标研究标的：美股高波动科技/存储/成长股及港股高弹性趋势股，重点研究验证标的包括
  SNDK.US（闪迪）、USAR.US、TSLA.US、PLTR.US、6869.HK（长飞光纤）、981.HK（中芯国际）。
- 不适用标的：极低流动性仙股，以及存在极端杠杆路径损耗的 2x 杠杆 ETF（如 7709.HK / 7747.HK，
  杠杆 ETF 建议优先使用 fast_trend_guard 或 vpa_breakout）。

策略经济学逻辑：
将日线收益率拆分为「隔夜收益 log(Open/PrevClose)」（机构/财报/跨市场信息流）与
「日内收益 log(Close/Open)」（散户情绪与盘中获利洗盘）。当近 N 日隔夜累计收益显著强于
日内累计收益，且当日再次出现隔夜强于日内的盘中回撤时低吸，持有数日或在日内强势修复时止盈。
"""

from __future__ import annotations

import math
from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec


class OvernightIntradayDivStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "隔夜-日内背离低吸"
    DESCRIPTION: ClassVar[str] = (
        "【短线因子策略｜目标研究：SNDK.US / USAR.US / TSLA.US / PLTR.US / 6869.HK / 981.HK（日线）】"
        "识别「隔夜机构定调走强 + 盘中洗盘回撤」的量价背离，在短期超卖窗口低吸，3~5 日或日内强势修复时止盈。"
        "不建议单独用于 2x 杠杆 ETF（如 7709.HK / 7747.HK）。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("lookback_days", "背离累计天数", "int", 5, 2, 20, 1, "累计统计隔夜减日内收益差的回看交易日数"),
        StrategyParamSpec("min_cum_div_pct", "最小累计背离(%)", "float", 1.5, 0.0, 15.0, 0.5, "近 N 日累计(隔夜-日内)收益差下限"),
        StrategyParamSpec("min_today_div_pct", "当日背离下限(%)", "float", 0.5, -3.0, 8.0, 0.25, "入场当日(隔夜-日内)收益差下限"),
        StrategyParamSpec("hold_days", "最大持有天数", "int", 3, 1, 15, 1, "短线波段到期平仓天数"),
        StrategyParamSpec("rebound_exit_pct", "日内修复止盈(%)", "float", 2.5, 0.5, 15.0, 0.5, "持仓后单日日内涨幅达到该阈值提前止盈"),
        StrategyParamSpec("stop_loss_pct", "硬止损阈值(%)", "float", 0.0, 0.0, 25.0, 1.0, "相对入场价跌幅止损（0 表示关闭）"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        lb = int(params.get("lookback_days", 5))
        hd = int(params.get("hold_days", 3))
        reb = float(params.get("rebound_exit_pct", 2.5))
        sl = float(params.get("stop_loss_pct", 0.0))
        return lb >= 2 and hd >= 1 and reb > 0.0 and sl >= 0.0

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        lb = int(self.params.get("lookback_days", 5))
        min_cum_div = float(self.params.get("min_cum_div_pct", 1.5)) / 100.0
        min_today_div = float(self.params.get("min_today_div_pct", 0.5)) / 100.0
        hold_days_max = int(self.params.get("hold_days", 3))
        rebound_exit = float(self.params.get("rebound_exit_pct", 2.5)) / 100.0
        stop_loss = float(self.params.get("stop_loss_pct", 0.0)) / 100.0

        bars = ctx.history(bar.symbol, lb + 5)
        if len(bars) < lb + 1:
            return []

        eps = 1e-9
        on_cum = 0.0
        id_cum = 0.0
        for i in range(-lb, 0):
            prev_c = max(bars[i - 1].close, eps)
            op = max(bars[i].open, eps)
            cl = max(bars[i].close, eps)
            on_cum += math.log(op / prev_c)
            id_cum += math.log(cl / op)

        cum_div = on_cum - id_cum
        today_on = math.log(max(bar.open, eps) / max(bars[-2].close, eps))
        today_id = math.log(max(bar.close, eps) / max(bar.open, eps))
        today_div = today_on - today_id

        indicators = {
            "cum_on_id_div_pct": round(cum_div * 100.0, 2),
            "today_on_id_div_pct": round(today_div * 100.0, 2),
            "today_id_ret_pct": round(today_id * 100.0, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        state_key = f"on_id_div:{self.name}:{bar.symbol}"
        st = ctx.state.setdefault(state_key, {"hold_days": 0, "entry_ref": 0.0})
        qty = ctx.position_qty(bar.symbol)

        if qty == 0:
            if cum_div >= min_cum_div and today_div >= min_today_div:
                st["hold_days"] = 0
                st["entry_ref"] = bar.close
                return [
                    self.make_signal(
                        bar,
                        SignalSide.BUY,
                        reason=(
                            f"隔夜强于日内背离低吸：{lb}日累计差 {cum_div * 100:+.2f}%，"
                            f"当日差 {today_div * 100:+.2f}%"
                        ),
                        indicators=indicators,
                    )
                ]
            return []

        st["hold_days"] = int(st.get("hold_days", 0)) + 1
        held = st["hold_days"]
        entry_ref = float(st.get("entry_ref") or bar.close)
        dd_from_entry = (bar.close / entry_ref - 1.0) if entry_ref > 0 else 0.0

        if stop_loss > 0.0 and dd_from_entry <= -stop_loss:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"触发硬止损：较信号参考价回撤 {dd_from_entry * 100:.2f}%",
                    indicators=indicators,
                )
            ]

        if today_id >= rebound_exit and held >= 1:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"日内强势修复止盈：当日日内涨幅 {today_id * 100:+.2f}%（持有 {held} 日）",
                    indicators=indicators,
                )
            ]

        if held >= hold_days_max:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"短线波段到期平仓（持有 {held}/{hold_days_max} 日）",
                    indicators=indicators,
                )
            ]

        return []
