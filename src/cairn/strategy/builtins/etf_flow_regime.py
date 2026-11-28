"""CSI 300 Flagship ETF Flow Regime Strategy (National-Team Pulse + Right-Side Trend).

Pure, zero-network strategy operating on:
1. Macro flow signal injected via `ctx.state["macro_csi300_ratio"]` (date -> ratio_pct),
   read strictly point-in-time (`date <= bar_local_day`, zero look-ahead).
2. Optional right-side price trend filter (`close > SMA(trend_ma_period)`).

Supports both:
- Strategy A (Pure National-Team Pulse): `trend_ma_period=0, pulse_weight=1.0`
- Strategy B (Tiered Dual-Engine, default): `trend_ma_period=60, pulse_weight=0.5`
  emitting `target_weight` in `{0.0, 0.5, 1.0}` with severe-outflow hard exit.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from cairn.core.models import Bar, Market, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_sma

_MARKET_TZ: dict[Market, ZoneInfo] = {
    Market.CN: ZoneInfo("Asia/Shanghai"),
    Market.HK: ZoneInfo("Asia/Hong_Kong"),
    Market.US: ZoneInfo("America/New_York"),
}


class EtfFlowRegimeStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "300ETF 宏观资金流双引擎"
    DESCRIPTION: ClassVar[str] = (
        "基于四大头部沪深300 ETF 占流通市值比（国家队逆周期托底/撤退指纹）叠加标的自身均线趋势的双引擎择时策略。"
        "默认 50% 仓位由国家队脉冲驱动（左侧托底）、50% 由 MA60 趋势驱动（右侧吃牛市），遇大额净赎回强制清仓风控；"
        "将趋势均线设为 0 且脉冲仓位设为 1.0 即切换为纯脉冲狙击模式。"
    )
    CATEGORY: ClassVar[str] = "macro"
    SUPPORTS_GRID: ClassVar[bool] = True
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec(
            "delta_window",
            "占比变动窗口(日)",
            "int",
            20,
            5,
            60,
            5,
            "计算 300ETF 占流通市值比变化的交易日回溯窗口",
        ),
        StrategyParamSpec(
            "buy_delta_pct",
            "脉冲买入门槛(%)",
            "float",
            0.15,
            0.05,
            0.50,
            0.05,
            "窗口内 300ETF 占比上升达到该百分点时，判定国家队/超级长线资金托底入场",
        ),
        StrategyParamSpec(
            "exit_delta_pct",
            "脉冲撤离门槛(%)",
            "float",
            -0.10,
            -0.40,
            -0.02,
            0.02,
            "窗口内 300ETF 占比回落跌破该百分点时，结束左侧脉冲护航仓位",
        ),
        StrategyParamSpec(
            "severe_outflow_pct",
            "猛卖清仓门槛(%)",
            "float",
            -0.15,
            -0.50,
            -0.05,
            0.05,
            "窗口内 300ETF 占比剧烈收缩跌破该阈值时，强制清仓至 0% 逃顶风控",
        ),
        StrategyParamSpec(
            "hold_days",
            "脉冲最大护航(日)",
            "int",
            240,
            20,
            360,
            20,
            "国家队脉冲信号触发后的最大保护持有交易日数",
        ),
        StrategyParamSpec(
            "trend_ma_period",
            "右侧均线周期",
            "int",
            60,
            0,
            250,
            10,
            "标的自身右侧趋势过滤均线周期；设为 0 表示关闭趋势引擎（纯脉冲模式）",
        ),
        StrategyParamSpec(
            "pulse_weight",
            "脉冲引擎仓位",
            "float",
            0.5,
            0.0,
            1.0,
            0.1,
            "国家队脉冲引擎分配的目标仓位比例（剩余 1 - pulse_weight 分配给右侧趋势引擎）",
        ),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        dw = int(params.get("delta_window", 20))
        buy_d = float(params.get("buy_delta_pct", 0.15))
        exit_d = float(params.get("exit_delta_pct", -0.10))
        sev_d = float(params.get("severe_outflow_pct", -0.15))
        hold = int(params.get("hold_days", 240))
        ma_p = int(params.get("trend_ma_period", 60))
        pw = float(params.get("pulse_weight", 0.5))
        return (
            dw >= 2
            and buy_d > 0.0
            and exit_d < 0.0
            and sev_d <= exit_d
            and hold >= 5
            and ma_p >= 0
            and 0.0 <= pw <= 1.0
            and (pw > 0.0 or ma_p > 0)
        )

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        lower = indicator_name.lower()
        if lower.startswith(("sma_", "ma_")):
            return "main"
        return "sub"

    def _get_macro_index(self, ctx: StrategyContext) -> tuple[list[str], list[float]] | None:
        cache_key = "_etf_flow_macro_sorted"
        cached = ctx.state.get(cache_key)
        if cached is not None:
            return cached

        raw_map = ctx.state.get("macro_csi300_ratio")
        if not isinstance(raw_map, dict) or not raw_map:
            return None

        items = sorted((str(k)[:10], float(v)) for k, v in raw_map.items() if v is not None)
        if not items:
            return None
        dates = [k for k, _ in items]
        vals = [v for _, v in items]
        pair = (dates, vals)
        ctx.state[cache_key] = pair
        return pair

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        delta_window = int(self.params.get("delta_window", 20))
        buy_delta = float(self.params.get("buy_delta_pct", 0.15))
        exit_delta = float(self.params.get("exit_delta_pct", -0.10))
        severe_outflow = float(self.params.get("severe_outflow_pct", -0.15))
        hold_days = int(self.params.get("hold_days", 240))
        trend_ma_period = int(self.params.get("trend_ma_period", 60))
        pulse_weight = max(0.0, min(1.0, float(self.params.get("pulse_weight", 0.5))))
        trend_weight = 0.0 if trend_ma_period <= 0 else max(0.0, 1.0 - pulse_weight)

        macro_pair = self._get_macro_index(ctx)
        if macro_pair is None:
            return []

        m_dates, m_vals = macro_pair
        tz = _MARKET_TZ[bar.market]
        local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

        # Point-in-time lookup: strictly <= local_day (zero look-ahead)
        pos_idx = bisect_right(m_dates, local_day) - 1
        if pos_idx < 0:
            return []

        ratio_now = m_vals[pos_idx]
        delta_val: float | None = None
        if pos_idx >= delta_window:
            delta_val = ratio_now - m_vals[pos_idx - delta_window]

        # Per-symbol state keyed so one StrategyContext can safely host multiple symbols if needed
        sym_key = f"_etf_flow_state:{self.name}:{bar.symbol.upper()}"
        st: dict[str, Any] = ctx.state.setdefault(
            sym_key,
            {"hold_remaining": 0, "last_day": None, "last_weight": 0.0},
        )
        is_new_day = st["last_day"] != local_day
        if is_new_day:
            st["last_day"] = local_day

        hold_rem = int(st["hold_remaining"])
        if delta_val is not None:
            if delta_val >= buy_delta:
                hold_rem = hold_days
            elif delta_val <= exit_delta:
                hold_rem = 0

        pulse_active = hold_rem > 0
        severe_exit = delta_val is not None and delta_val <= severe_outflow

        closes = ctx.closes(bar.symbol)
        sma_val = calc_sma(closes, trend_ma_period) if trend_ma_period > 0 else None
        trend_active = sma_val is not None and bar.close > sma_val

        if severe_exit:
            desired_weight = 0.0
            regime_tag = "猛卖清仓风控"
        else:
            desired_weight = 0.0
            if pulse_active:
                desired_weight += pulse_weight
            if trend_active:
                desired_weight += trend_weight
            desired_weight = round(min(1.0, max(0.0, desired_weight)), 4)
            if pulse_active and trend_active:
                regime_tag = "双引擎共振(脉冲+趋势)"
            elif pulse_active:
                regime_tag = "国家队脉冲左侧护航"
            elif trend_active:
                regime_tag = "右侧均线趋势多头"
            else:
                regime_tag = "空仓观望"

        # Decrement hold timer once per local trading day
        if is_new_day and hold_rem > 0:
            st["hold_remaining"] = hold_rem - 1
        else:
            st["hold_remaining"] = hold_rem

        # Record indicator overlays for charting
        snap: dict[str, float | int] = {
            "CSI300_ETF_RATIO_PCT": round(ratio_now, 4),
            "TARGET_WEIGHT_PCT": round(desired_weight * 100.0, 1),
        }
        if delta_val is not None:
            snap[f"CSI300_RATIO_D{delta_window}"] = round(delta_val, 4)
        if sma_val is not None:
            snap[f"SMA_{trend_ma_period}"] = round(sma_val, 4)
        ctx.record_indicator_snapshot(bar.timestamp, snap)

        prev_weight = float(st["last_weight"])
        if abs(desired_weight - prev_weight) < 1e-6:
            return []

        st["last_weight"] = desired_weight
        side = SignalSide.BUY if desired_weight > prev_weight else SignalSide.SELL
        delta_str = f"{delta_val:+.3f}%" if delta_val is not None else "N/A"
        reason = (
            f"{regime_tag}：目标仓位 {prev_weight * 100:.0f}% → {desired_weight * 100:.0f}%"
            f"（300ETF占比 {ratio_now:.3f}%，{delta_window}日变动 {delta_str}）"
        )
        ind_payload: dict[str, float | str] = {
            "csi300_etf_ratio_pct": round(ratio_now, 4),
            "target_weight": desired_weight,
            "regime": regime_tag,
        }
        if delta_val is not None:
            ind_payload[f"ratio_delta_{delta_window}d"] = round(delta_val, 4)
        if sma_val is not None:
            ind_payload[f"sma_{trend_ma_period}"] = round(sma_val, 4)

        return [
            self.make_signal(
                bar,
                side,
                reason=reason,
                indicators=ind_payload,
                strength=max(0.1, abs(desired_weight - prev_weight)),
                target_weight=desired_weight,
            )
        ]
