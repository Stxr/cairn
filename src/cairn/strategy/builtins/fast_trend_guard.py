"""Fast Trend Guard Strategy (Anti-Volatility-Drag for 2x Leveraged ETFs & Ultra-High-Vol Tech).

目标研究标的与周期（实证结论）：
- 适用周期：日线（day）。
- 目标研究标的：极高波动（年化波动率 80%–190%）与 2x 杠杆 ETF 标的，重点研究验证标的包括
  7709.HK（南方东英两倍做多 SK 海力士）、7747.HK（南方两倍做多三星电子）、
  MU.US（美光科技）、SNDK.US（闪迪）、6869.HK（长飞光纤）。
- 核心风控目的：2x 杠杆 ETF 在单边下跌段具有剧烈波动率损耗（如 7709.HK 曾经历 90%+ 最大回撤），
  逆势超跌抄底极易深套；本策略通过快慢 EMA 右侧过滤与防追高乖离限制，只参与右侧主升段，
  一旦收盘跌破慢线立即空仓防深回撤。
"""

from __future__ import annotations

import math
from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_ema_series


class FastTrendGuardStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "高波防损耗快趋势"
    DESCRIPTION: ClassVar[str] = (
        "【短线因子策略｜目标研究：7709.HK（两倍海力士）/ 7747.HK（两倍三星）/ MU.US / SNDK.US / 6869.HK（日线）】"
        "专为年化波动 80%–190% 的 2x 杠杆 ETF 与高波科技股设计：快慢均线（EMA5/EMA15）右侧确认并过滤极端乖离追高，"
        "跌破慢线果断空仓，规避杠杆路径损耗与深回撤。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("fast_period", "快线 EMA 周期", "int", 5, 2, 20, 1, "捕捉快速启动的短期均线周期"),
        StrategyParamSpec("slow_period", "慢线 EMA 周期", "int", 15, 6, 60, 1, "判定多空分界与风控离场的慢线周期"),
        StrategyParamSpec("max_chase_pct", "最大追高乖离(%)", "float", 25.0, 5.0, 60.0, 5.0, "入场时收盘价相对慢线的最大允许涨幅（防高潮追顶）"),
        StrategyParamSpec("vol_window", "波动率观察窗口", "int", 10, 5, 30, 1, "用于指标面板展示的短期年化波动率计算窗口"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        fp = int(params.get("fast_period", 5))
        sp = int(params.get("slow_period", 15))
        chase = float(params.get("max_chase_pct", 25.0))
        return 2 <= fp < sp and chase > 0.0

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        fp = int(self.params.get("fast_period", 5))
        sp = int(self.params.get("slow_period", 15))
        max_chase = float(self.params.get("max_chase_pct", 25.0)) / 100.0
        vol_w = int(self.params.get("vol_window", 10))

        need = max(sp, vol_w) + 5
        bars = ctx.history(bar.symbol, need + 20)
        if len(bars) < max(sp, vol_w + 1) + 2:
            return []

        closes = [b.close for b in bars]
        fast_series = calc_ema_series(closes, fp)
        slow_series = calc_ema_series(closes, sp)
        if not fast_series or not slow_series:
            return []

        ema_fast = fast_series[-1]
        ema_slow = slow_series[-1]
        dist_slow = (bar.close / max(ema_slow, 1e-9)) - 1.0

        rets = [closes[i] / max(closes[i - 1], 1e-9) - 1.0 for i in range(-vol_w, 0)]
        mu = sum(rets) / len(rets)
        ann_vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(len(rets), 1)) * math.sqrt(252.0)

        indicators = {
            f"ema_{fp}": round(ema_fast, 4),
            f"ema_{sp}": round(ema_slow, 4),
            "dist_slow_pct": round(dist_slow * 100.0, 2),
            "rv_ann_pct": round(ann_vol * 100.0, 1),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        qty = ctx.position_qty(bar.symbol)
        if qty == 0:
            if ema_fast > ema_slow and bar.close > ema_fast and dist_slow <= max_chase:
                return [
                    self.make_signal(
                        bar,
                        SignalSide.BUY,
                        reason=(
                            f"右侧快趋势启动：EMA{fp}({ema_fast:.2f}) > EMA{sp}({ema_slow:.2f})，"
                            f"乖离 {dist_slow * 100:+.1f}%，年化波动 {ann_vol * 100:.0f}%"
                        ),
                        indicators=indicators,
                    )
                ]
            return []

        if bar.close < ema_slow or ema_fast < ema_slow:
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=(
                        f"防损耗快趋势离场：收盘 {bar.close:.2f} 弱于 EMA{sp}({ema_slow:.2f}) "
                        f"或快慢线死叉"
                    ),
                    indicators=indicators,
                )
            ]

        return []
