"""Fast Trend Guard Strategy V2 (Anti-Volatility-Drag + Climax Trailing Stop for High-Vol & 2x ETFs).

目标研究标的与周期（实证结论）：
- 适用周期：日线（day）；亦兼容 1h 周期（建议按 ~7x 缩放快慢线至 35/140）。
- 目标研究标的：极高波动（年化波动率 80%–190%）与 2x 杠杆 ETF 标的，重点研究验证标的包括
  7709.HK（南方东英两倍做多 SK 海力士）、7747.HK（南方两倍做多三星电子）、
  AGQ.US（2x 做多白银 ETF）、SNDK.US（闪迪）、MU.US（美光科技）、6869.HK（长飞光纤）。
- 核心架构（V2 吃肉 + 防崩升级）：
  1. 右侧启动与高乖离试探：EMA_fast > EMA_slow 且收盘站稳快线时入场；乖离在 max_chase_pct 内满仓，
     超出时半仓试探并在乖离收敛后补满，减少主升起飞段踏空。
  2. 浮盈安全垫非对称离场：入场初期最大浮盈未达 profit_cushion_pct 时维持紧止损（收盘跌破慢线即离场，
     抑制震荡/熊市假突破）；一旦坐稳主升浪（浮盈达标），切换为「均线死叉 或 急跌深破 EMA_slow - k×ATR14」
     宽容持仓，彻底过滤主升浪中途 1~2 日正常洗盘卖飞。
  3. 盘中移动止损防崩盘（高潮安全绳 / 常驻防崩线）：当进入加速高潮（相对慢线乖离 ≥ max(满仓乖离, 35%)）
     自动按持仓最高价回撤 climax_trail_pct 挂单调上移的盘中触价止损位（STOP_PRICE）；同时支持随时开启
     hard_stop_pct 全天候防崩移动止损，抵御白银/2x ETF 式的单日腰斩闪崩。
"""

from __future__ import annotations

import math
from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.strategy.base import (
    BaseStrategy,
    StrategyContext,
    StrategyParamSpec,
    calc_atr,
    calc_ema_series,
)


class FastTrendGuardStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "高波防损耗快趋势"
    DESCRIPTION: ClassVar[str] = (
        "【短线因子策略｜目标研究：7709.HK（两倍海力士）/ 7747.HK（两倍三星）/ AGQ.US（两倍白银）/ SNDK.US / MU.US / 6869.HK（日线）】"
        "专为年化波动 80%–190% 的 2x 杠杆 ETF 与高波科技股设计：EMA5/EMA20 右侧确认、浮盈安全垫抗洗盘、"
        "均线死叉/ATR 深破离场，并内置高潮期与全天候盘中移动止损（STOP_PRICE），主升多吃肉、崩盘及时逃。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("fast_period", "快线 EMA 周期", "int", 5, 2, 20, 1, "捕捉快速启动的短期均线周期"),
        StrategyParamSpec("slow_period", "慢线 EMA 周期", "int", 20, 6, 60, 1, "判定多空分界与趋势中枢的慢线周期"),
        StrategyParamSpec(
            "max_chase_pct",
            "满仓追高乖离(%)",
            "float",
            30.0,
            5.0,
            60.0,
            5.0,
            "入场乖离不超过该值时满仓，超过时半仓试探并在收敛后加满",
        ),
        StrategyParamSpec(
            "crash_atr_mult",
            "急跌深破 ATR 倍数",
            "float",
            1.2,
            0.0,
            4.0,
            0.2,
            "坐稳趋势后仅在死叉或收盘深破 EMA慢线-k×ATR14 时离场；设 0 退回单日破慢线离场",
        ),
        StrategyParamSpec(
            "profit_cushion_pct",
            "浮盈安全垫(%)",
            "float",
            8.0,
            0.0,
            30.0,
            2.0,
            "最大浮盈达标后切换为宽容死叉持仓，未达标前跌破慢线即止损（0 为全程死叉持仓）",
        ),
        StrategyParamSpec(
            "climax_trail_pct",
            "高潮移动止损(%)",
            "float",
            18.0,
            0.0,
            35.0,
            1.0,
            "乖离进入加速高潮（≥35%）后按持仓最高价回撤该比例挂盘中移动止损（0 关闭）",
        ),
        StrategyParamSpec(
            "hard_stop_pct",
            "常驻防崩止损(%)",
            "float",
            0.0,
            0.0,
            35.0,
            1.0,
            "全天候生效的持仓最高价盘中移动止损（0 关闭；如设 25 随时跌破高点 25% 自动卖出）",
        ),
        StrategyParamSpec("vol_window", "波动率观察窗口", "int", 10, 5, 30, 1, "用于指标面板展示的短期年化波动率计算窗口"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        fp = int(params.get("fast_period", 5))
        sp = int(params.get("slow_period", 20))
        chase = float(params.get("max_chase_pct", 30.0))
        crash_atr = float(params.get("crash_atr_mult", 1.2))
        cushion = float(params.get("profit_cushion_pct", 8.0))
        climax_trail = float(params.get("climax_trail_pct", 18.0))
        hard_stop = float(params.get("hard_stop_pct", 0.0))
        return (
            2 <= fp < sp
            and chase > 0.0
            and crash_atr >= 0.0
            and cushion >= 0.0
            and 0.0 <= climax_trail < 100.0
            and 0.0 <= hard_stop < 100.0
        )

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        fp = int(self.params.get("fast_period", 5))
        sp = int(self.params.get("slow_period", 20))
        max_chase = float(self.params.get("max_chase_pct", 30.0)) / 100.0
        crash_atr = float(self.params.get("crash_atr_mult", 1.2))
        cushion = float(self.params.get("profit_cushion_pct", 8.0)) / 100.0
        climax_trail = float(self.params.get("climax_trail_pct", 18.0)) / 100.0
        hard_stop = float(self.params.get("hard_stop_pct", 0.0)) / 100.0
        vol_w = int(self.params.get("vol_window", 10))
        climax_arm_dist = max(max_chase, 0.35)

        need = max(sp, vol_w, 14) + 5
        bars = ctx.history(bar.symbol, need + 30)
        if len(bars) < max(sp, vol_w + 1, 15) + 2:
            return []

        closes = [b.close for b in bars]
        fast_series = calc_ema_series(closes, fp)
        slow_series = calc_ema_series(closes, sp)
        if not fast_series or not slow_series:
            return []

        ema_fast = fast_series[-1]
        ema_slow = slow_series[-1]
        atr14 = calc_atr(bars, 14) or 0.0
        dist_slow = (bar.close / max(ema_slow, 1e-9)) - 1.0

        rets = [closes[i] / max(closes[i - 1], 1e-9) - 1.0 for i in range(-vol_w, 0)]
        mu = sum(rets) / len(rets)
        ann_vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(len(rets), 1)) * math.sqrt(252.0)

        indicators: dict[str, float] = {
            f"ema_{fp}": round(ema_fast, 4),
            f"ema_{sp}": round(ema_slow, 4),
            "dist_slow_pct": round(dist_slow * 100.0, 2),
            "rv_ann_pct": round(ann_vol * 100.0, 1),
        }

        state_key = f"ftg:{self.name}:{bar.symbol.upper()}"
        st = ctx.state.setdefault(
            state_key,
            {
                "peak_high": 0.0,
                "max_profit": 0.0,
                "climax_armed": False,
                "stop_price": 0.0,
                "target_w": 0.0,
                "entry_ref": 0.0,
            },
        )

        pos = ctx.positions.get(bar.symbol.upper())
        qty = pos.quantity if pos is not None else 0

        if qty == 0:
            ctx.clear_stop_loss(bar.symbol)
            st["peak_high"] = 0.0
            st["max_profit"] = 0.0
            st["climax_armed"] = False
            st["stop_price"] = 0.0
            st["target_w"] = 0.0
            st["entry_ref"] = 0.0
            ctx.record_indicator_snapshot(bar.timestamp, indicators)

            # 1-bar cooldown after intraday stop-out so we never chase back on the exact stop bar
            if ctx.was_stopped_on_bar(bar.symbol, bar.timestamp):
                return []

            if ema_fast > ema_slow and bar.close > ema_fast:
                if dist_slow <= max_chase:
                    st["target_w"] = 1.0
                    st["entry_ref"] = bar.close
                    st["peak_high"] = bar.high
                    stop_hint = ""
                    if hard_stop > 0.0:
                        init_stop = round(bar.high * (1.0 - hard_stop), 4)
                        indicators["stop_price"] = init_stop
                        stop_hint = f"，参考防崩止损 {init_stop:.2f}"
                    return [
                        self.make_signal(
                            bar,
                            SignalSide.BUY,
                            target_weight=1.0,
                            reason=(
                                f"右侧快趋势启动：EMA{fp}({ema_fast:.2f}) > EMA{sp}({ema_slow:.2f})，"
                                f"乖离 {dist_slow * 100:+.1f}%，年化波动 {ann_vol * 100:.0f}%{stop_hint}"
                            ),
                            indicators=indicators,
                        )
                    ]
                if crash_atr > 0.0:
                    st["target_w"] = 0.5
                    st["entry_ref"] = bar.close
                    st["peak_high"] = bar.high
                    return [
                        self.make_signal(
                            bar,
                            SignalSide.BUY,
                            target_weight=0.5,
                            reason=(
                                f"高乖离半仓试探：EMA{fp}({ema_fast:.2f}) > EMA{sp}({ema_slow:.2f})，"
                                f"乖离 {dist_slow * 100:+.1f}% > {max_chase * 100:.0f}%，先建 50% 仓位防踏空"
                            ),
                            indicators=indicators,
                        )
                    ]
            return []

        # --- Holding position ---
        ref_cost = pos.avg_cost if (pos is not None and pos.avg_cost > 0.0) else float(st.get("entry_ref") or bar.close)
        st["peak_high"] = max(float(st.get("peak_high", 0.0)), bar.high)
        profit = (bar.close / max(ref_cost, 1e-9)) - 1.0
        st["max_profit"] = max(float(st.get("max_profit", 0.0)), profit)

        if climax_trail > 0.0 and dist_slow >= climax_arm_dist:
            st["climax_armed"] = True

        # Asymmetric exit: tight before profit cushion is earned; dead-cross + ATR crash guard once riding trend
        use_wide = crash_atr > 0.0 and (cushion <= 0.0 or st["max_profit"] >= cushion)
        if use_wide:
            crash_floor = ema_slow - crash_atr * atr14
            dead_cross = ema_fast < ema_slow
            deep_crash = atr14 > 0.0 and bar.close < crash_floor
            exit_hit = dead_cross or deep_crash
            if dead_cross:
                exit_reason = (
                    f"快慢线死叉离场：EMA{fp}({ema_fast:.2f}) < EMA{sp}({ema_slow:.2f})，"
                    f"收盘 {bar.close:.2f}，规避下行损耗"
                )
            else:
                exit_reason = (
                    f"急跌深破离场：收盘 {bar.close:.2f} 跌破防崩线 {crash_floor:.2f} "
                    f"(EMA{sp}-{crash_atr:.1f}×ATR14)"
                )
        else:
            exit_hit = bar.close < ema_slow or ema_fast < ema_slow
            exit_reason = (
                f"防损耗紧止损离场：收盘 {bar.close:.2f} 弱于 EMA{sp}({ema_slow:.2f}) 或快慢线死叉"
            )

        if exit_hit:
            ctx.clear_stop_loss(bar.symbol)
            st["stop_price"] = 0.0
            st["target_w"] = 0.0
            ctx.record_indicator_snapshot(bar.timestamp, indicators)
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    target_weight=0.0,
                    reason=exit_reason,
                    indicators=indicators,
                )
            ]

        # Arm / ratchet monotonic resting protective stop-loss for NEXT bar (zero look-ahead)
        stop_candidates: list[tuple[float, str]] = []
        peak_high = float(st["peak_high"])
        if hard_stop > 0.0 and peak_high > 0.0:
            stop_candidates.append(
                (
                    peak_high * (1.0 - hard_stop),
                    f"盘中常驻防崩止损触发：跌破持仓高点 {peak_high:.2f} 回撤 {hard_stop * 100:.0f}% 线",
                )
            )
        if st["climax_armed"] and climax_trail > 0.0 and peak_high > 0.0:
            stop_candidates.append(
                (
                    peak_high * (1.0 - climax_trail),
                    f"高潮盘中移动止损触发：乖离曾达高潮，跌破高点 {peak_high:.2f} 回撤 {climax_trail * 100:.0f}% 安全线",
                )
            )

        prev_stop = float(st.get("stop_price", 0.0))
        if stop_candidates:
            best_px, best_reason = max(stop_candidates, key=lambda item: item[0])
            active_stop = max(prev_stop, best_px)
            st["stop_price"] = active_stop
            indicators["stop_price"] = round(active_stop, 4)
            ctx.set_stop_loss(bar.symbol, active_stop, reason=best_reason)
        else:
            ctx.clear_stop_loss(bar.symbol)
            st["stop_price"] = 0.0

        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        # Scale up from half-position probe to full position once chase cools down
        if float(st.get("target_w", 1.0)) < 0.95 and ema_fast > ema_slow and bar.close > ema_fast and dist_slow <= max_chase:
            st["target_w"] = 1.0
            return [
                self.make_signal(
                    bar,
                    SignalSide.BUY,
                    target_weight=1.0,
                    reason=(
                        f"乖离收敛补满仓位：EMA{fp}({ema_fast:.2f}) > EMA{sp}({ema_slow:.2f})，"
                        f"乖离回落至 {dist_slow * 100:+.1f}% ≤ {max_chase * 100:.0f}%"
                    ),
                    indicators=indicators,
                )
            ]

        return []
