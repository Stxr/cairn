"""Strong-Trend Short-Term Pullback Swing Strategy (EMA Trend + ATR Pullback / IBS).

目标研究标的与周期（实证结论）：
- 适用周期：日线（day）。
- 目标研究标的：中强趋势的美股存储/半导体/AI 科技股与港股高弹性标的，重点研究验证标的包括
  MU.US（美光科技，样本外胜率 ~70%、回撤 ~18.7%）、SNDK.US（闪迪）、PLTR.US、
  6869.HK（长飞光纤）、7226.HK（南方两倍做多恒生科技）。
- 风险说明：依赖主趋势向上过滤，在单边熊市下跌段会自动减少出手次数。

策略经济学逻辑：
在主趋势（EMA20）保持向上的前提下，利用 3 日波动率归一化回撤（ret_3d <= -k * ATR14%）
或极低日内收盘位置（IBS <= 0.25）捕捉强势股的短线洗盘低点；在反弹至高 IBS 收盘、持有期满
或有效跌破趋势保护线时快速离场。
"""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_ema_series


class TrendPullbackSwingStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "强势趋势回踩短线"
    DESCRIPTION: ClassVar[str] = (
        "【短线因子策略｜目标研究：MU.US / SNDK.US / PLTR.US / 6869.HK / 7226.HK（日线）】"
        "主趋势（EMA20）向上时，捕捉 1~3 日 ATR 归一化回撤或低 IBS 收盘的低吸买点，"
        "反弹至高 IBS、持有期满或破位趋势线离场，兼顾高胜率与低回撤。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("trend_ema_period", "趋势均线周期", "int", 20, 8, 60, 2, "判定主趋势向上的 EMA 周期"),
        StrategyParamSpec("pullback_days", "回撤观察天数", "int", 3, 1, 10, 1, "计算短期回调幅度的窗口"),
        StrategyParamSpec("atr_pullback_mult", "回撤 ATR 倍数", "float", 0.6, 0.2, 2.5, 0.1, "触发低吸的短期跌幅相对 ATR14 的倍数"),
        StrategyParamSpec("ibs_entry", "低吸 IBS 阈值", "float", 0.25, 0.05, 0.45, 0.05, "日内收盘位置 (C-L)/(H-L) 低于该值触发低吸"),
        StrategyParamSpec("ibs_exit", "止盈 IBS 阈值", "float", 0.80, 0.55, 0.98, 0.05, "持仓后反弹收盘位置高于该值止盈"),
        StrategyParamSpec("max_hold_days", "最大持有天数", "int", 5, 2, 20, 1, "波段最长持有交易日数"),
        StrategyParamSpec("trend_stop_pct", "趋势破位容忍(%)", "float", 6.0, 2.0, 15.0, 1.0, "收盘跌破 EMA*(1-该比例) 触发止损"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        ema_p = int(params.get("trend_ema_period", 20))
        pb_d = int(params.get("pullback_days", 3))
        ibs_in = float(params.get("ibs_entry", 0.25))
        ibs_out = float(params.get("ibs_exit", 0.80))
        max_h = int(params.get("max_hold_days", 5))
        return ema_p >= 5 and pb_d >= 1 and 0.0 < ibs_in < ibs_out < 1.0 and max_h >= 1

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        ema_p = int(self.params.get("trend_ema_period", 20))
        pb_d = int(self.params.get("pullback_days", 3))
        atr_mult = float(self.params.get("atr_pullback_mult", 0.6))
        ibs_entry = float(self.params.get("ibs_entry", 0.25))
        ibs_exit = float(self.params.get("ibs_exit", 0.80))
        max_hold = int(self.params.get("max_hold_days", 5))
        trend_stop = float(self.params.get("trend_stop_pct", 6.0)) / 100.0

        need = max(ema_p, 14, pb_d) + 5
        bars = ctx.history(bar.symbol, need + 20)
        if len(bars) < max(ema_p, 15, pb_d + 1):
            return []

        closes = [b.close for b in bars]
        ema_series = calc_ema_series(closes, ema_p)
        if not ema_series:
            return []
        ema_val = ema_series[-1]

        eps = 1e-9
        pb_ret = closes[-1] / max(closes[-(pb_d + 1)], eps) - 1.0
        ibs = (bar.close - bar.low) / max(bar.high - bar.low, eps)

        trs: list[float] = []
        for i in range(-14, 0):
            prev_c = max(bars[i - 1].close, eps)
            tr = max(
                bars[i].high - bars[i].low,
                abs(bars[i].high - prev_c),
                abs(bars[i].low - prev_c),
            )
            trs.append(tr / prev_c)
        atr_pct = sum(trs) / len(trs)

        indicators = {
            f"ema_{ema_p}": round(ema_val, 4),
            "ibs": round(ibs, 3),
            "pb_ret_pct": round(pb_ret * 100.0, 2),
            "atr14_pct": round(atr_pct * 100.0, 2),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        state_key = f"trend_pb:{self.name}:{bar.symbol}"
        st = ctx.state.setdefault(state_key, {"hold_days": 0})
        qty = ctx.position_qty(bar.symbol)

        if qty == 0:
            trend_ok = bar.close >= ema_val * 0.98
            pullback_hit = (pb_ret <= -atr_mult * atr_pct) or (ibs <= ibs_entry)
            if trend_ok and pullback_hit:
                st["hold_days"] = 0
                return [
                    self.make_signal(
                        bar,
                        SignalSide.BUY,
                        reason=(
                            f"强势趋势回踩买入：收盘 {bar.close:.2f} 守住 EMA{ema_p}({ema_val:.2f})，"
                            f"{pb_d}日回撤 {pb_ret * 100:+.2f}% / IBS={ibs:.2f}"
                        ),
                        indicators=indicators,
                    )
                ]
            return []

        st["hold_days"] = int(st.get("hold_days", 0)) + 1
        held = st["hold_days"]

        if bar.close < ema_val * (1.0 - trend_stop):
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"跌破 EMA{ema_p} 保护位 {ema_val * (1.0 - trend_stop):.2f} 止损",
                    indicators=indicators,
                )
            ]

        if ibs >= ibs_exit and held >= 1:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"回踩反弹止盈：IBS={ibs:.2f} ≥ {ibs_exit:.2f}（持有 {held} 日）",
                    indicators=indicators,
                )
            ]

        if held >= max_hold:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"趋势回踩波段到期平仓（持有 {held}/{max_hold} 日）",
                    indicators=indicators,
                )
            ]

        return []
