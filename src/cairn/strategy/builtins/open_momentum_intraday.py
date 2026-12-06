"""Intraday Opening Momentum Strategy with Mandatory End-of-Day Flat Exit (Zero Overnight Risk).

目标研究标的与周期（实证结论）：
- 适用周期：日内分钟线（1m / 5m，推荐 1m 或 5m）。
- 目标研究标的：开盘 15~30 分钟机构定调后呈现日内强延续的高波标的，重点研究验证标的包括
  SNDK.US（闪迪，样本内外 15m 多头夏普 1.63 / 2.48、胜率 56%~60%）、
  TSLA.US（特斯拉）、6869.HK（长飞光纤）、7709.HK（两倍海力士，仅建议在日线多头阶段顺势使用）。
- 不适用标的：MU.US / NVDA.US / GOOGL.US（盘初更容易均值回归，不适合纯开盘追涨）以及 A 股 T+1 标的。

策略经济学逻辑：
锁定每个交易日开盘后前 N 分钟（如 15 分钟）的累计涨幅：若涨幅超过阈值且处于合理上限内，
确认盘初机构资金单边定调并顺势入场；盘中设回撤止损保护，并于收盘前若干分钟（默认 15:55）
强制平仓，彻底剥离隔夜跳空风险。
"""

from __future__ import annotations

from typing import Any, ClassVar

from cairn.core.models import MARKET_TIMEZONES, Bar, Market, Period, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec

_PERIOD_MINUTES: dict[Period, int] = {
    Period.MIN_1: 1,
    Period.MIN_5: 5,
    Period.MIN_15: 15,
    Period.MIN_30: 30,
    Period.MIN_60: 60,
}


class OpenMomentumIntradayStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "日内开盘动量（零隔夜）"
    DESCRIPTION: ClassVar[str] = (
        "【短线高频策略｜目标研究：SNDK.US / TSLA.US / 6869.HK / 7709.HK（1m/5m 分钟线，仅 T+0 市场）】"
        "统计开盘前 N 分钟（默认 15m）涨幅，强势定调时顺势做多，盘中附带止损并于收盘前 5 分钟强制平仓，"
        "彻底规避隔夜跳空风险。不建议用于 MU.US / NVDA.US / A股 T+1。"
    )
    CATEGORY: ClassVar[str] = "volume_price"
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("opening_minutes", "开盘观察分钟数", "int", 15, 5, 60, 5, "衡量盘初动量的开盘时间窗口（分钟）"),
        StrategyParamSpec("min_open_ret_pct", "最小开盘涨幅(%)", "float", 0.8, 0.2, 5.0, 0.2, "触发做多的开盘窗口最小涨幅"),
        StrategyParamSpec("max_open_ret_pct", "最大开盘涨幅(%)", "float", 8.0, 2.0, 20.0, 1.0, "过滤极端高开脉冲的上限（防追高）"),
        StrategyParamSpec("stop_loss_pct", "盘中硬止损(%)", "float", 3.5, 0.5, 15.0, 0.5, "相对入场参考价的盘中止损幅度（0 关闭）"),
        StrategyParamSpec("exit_before_close_min", "尾盘提前平仓(分)", "int", 5, 2, 30, 1, "收盘前 N 分钟强制平仓（美股/港股均为 16:00 收盘）"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        om = int(params.get("opening_minutes", 15))
        lo = float(params.get("min_open_ret_pct", 0.8))
        hi = float(params.get("max_open_ret_pct", 8.0))
        sl = float(params.get("stop_loss_pct", 3.5))
        ebc = int(params.get("exit_before_close_min", 5))
        return 5 <= om <= 90 and 0.0 < lo < hi and sl >= 0.0 and 1 <= ebc <= 60

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        if not bar.period.is_intraday or bar.market == Market.CN:
            # Intraday EOD flat exit requires intraday bars and T+0 settlement (US/HK)
            return []

        opening_min = int(self.params.get("opening_minutes", 15))
        min_ret = float(self.params.get("min_open_ret_pct", 0.8)) / 100.0
        max_ret = float(self.params.get("max_open_ret_pct", 8.0)) / 100.0
        stop_loss = float(self.params.get("stop_loss_pct", 3.5)) / 100.0
        exit_before = int(self.params.get("exit_before_close_min", 5))

        tz = MARKET_TIMEZONES[bar.market]
        local_dt = bar.timestamp.astimezone(tz)
        day_key = local_dt.strftime("%Y-%m-%d")
        mod = local_dt.hour * 60 + local_dt.minute

        # Regular session open=09:30 (570), close=16:00 (960) for both US & HK
        session_open_mod = 570
        session_close_mod = 960
        if not bar.is_rth or mod < session_open_mod or mod > session_close_mod:
            # Safety net for half-day early closes (e.g. US 13:00 ET) under `session=all`:
            # if a position somehow stayed open past regular close into Post/Overnight, flatten immediately.
            sym_key = bar.symbol.upper()
            pos = ctx.positions.get(sym_key)
            state_key = f"open_mom:{self.name}:{bar.symbol}"
            st = ctx.state.get(state_key)
            holding_ext = (
                pos.quantity > 0
                if pos is not None
                else bool(st and st.get("virtual_holding", False))
            )
            if holding_ext and mod > session_open_mod:
                if st is not None:
                    st["virtual_holding"] = False
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason="常规盘外强制平仓兜底（半日市/盘后清仓，零隔夜风险）",
                        indicators={"session": bar.session},
                    )
                ]
            return []

        bar_mins = _PERIOD_MINUTES.get(bar.period, 1)
        elapsed_after_close_of_bar = (mod - session_open_mod) + bar_mins
        exit_mod = session_close_mod - exit_before

        state_key = f"open_mom:{self.name}:{bar.symbol}"
        st = ctx.state.get(state_key)
        window_grace = max(bar_mins, 5)
        if st is None or st["day"] != day_key:
            # Recover true session open and whether the opening window already elapsed
            # from warmed-up ctx.history (critical for mid-session live restarts).
            same_day_bars: list[Bar] = []
            for hb in ctx.history(bar.symbol):
                if hb.timestamp > bar.timestamp:
                    continue
                hb_local = hb.timestamp.astimezone(tz)
                if hb_local.strftime("%Y-%m-%d") != day_key:
                    continue
                hb_mod = hb_local.hour * 60 + hb_local.minute
                if session_open_mod <= hb_mod <= session_close_mod:
                    same_day_bars.append(hb)
            same_day_bars.sort(key=lambda b: b.timestamp)
            first_bar = same_day_bars[0] if same_day_bars else bar
            first_local = first_bar.timestamp.astimezone(tz)
            first_mod = first_local.hour * 60 + first_local.minute

            prior_bars = [b for b in same_day_bars if b.timestamp < bar.timestamp]
            window_passed_before = any(
                ((b.timestamp.astimezone(tz).hour * 60 + b.timestamp.astimezone(tz).minute) - session_open_mod)
                + bar_mins
                >= opening_min
                for b in prior_bars
            )
            missed_open = first_mod > session_open_mod + window_grace
            past_window = elapsed_after_close_of_bar > opening_min + window_grace

            st = {
                "day": day_key,
                "day_open": first_bar.open,
                "entered_today": False,
                "virtual_holding": False,
                "entry_ref": 0.0,
                "open_ret": 0.0,
                "evaluated": bool(window_passed_before or missed_open or past_window),
                "missed_open": bool(missed_open),
            }
            ctx.state[state_key] = st

        day_open = float(st["day_open"])
        cur_ret = (bar.close / day_open - 1.0) if day_open > 0 else 0.0
        # BacktestEngine & QuoteHub(PAPER) seed ctx.positions[sym]; SIGNAL_ONLY relies on virtual_holding
        sym_key = bar.symbol.upper()
        pos = ctx.positions.get(sym_key)
        holding = (
            pos.quantity > 0
            if pos is not None
            else bool(st.get("virtual_holding", False))
        )

        indicators = {
            "open_window_ret_pct": round(cur_ret * 100.0, 2),
            "day_open": round(day_open, 4),
        }
        ctx.record_indicator_snapshot(bar.timestamp, indicators)

        # Mandatory end-of-day flat exit (zero overnight risk)
        if holding and mod >= exit_mod:
            st["virtual_holding"] = False
            return [
                self.make_signal(
                    bar,
                    SignalSide.SELL,
                    reason=f"尾盘强制平仓（零隔夜风险，当日累计 {cur_ret * 100:+.2f}%）",
                    indicators=indicators,
                )
            ]

        # Intraday hard stop-loss while holding
        if holding and stop_loss > 0.0:
            entry_ref = float(
                st.get("entry_ref")
                or (pos.avg_cost if pos is not None and pos.avg_cost > 0 else 0.0)
                or day_open
            )
            pnl = (bar.close / entry_ref - 1.0) if entry_ref > 0 else 0.0
            if pnl <= -stop_loss:
                st["virtual_holding"] = False
                return [
                    self.make_signal(
                        bar,
                        SignalSide.SELL,
                        reason=f"盘中硬止损离场：较入场参考价回撤 {pnl * 100:.2f}%",
                        indicators=indicators,
                    )
                ]

        # Evaluate opening momentum ONCE right when the opening N-minute window completes
        if (
            not holding
            and not st["evaluated"]
            and not st.get("missed_open")
            and opening_min <= elapsed_after_close_of_bar <= opening_min + window_grace
            and mod < exit_mod - 15
        ):
            st["evaluated"] = True
            st["open_ret"] = cur_ret
            if min_ret <= cur_ret <= max_ret:
                st["entered_today"] = True
                st["virtual_holding"] = True
                st["entry_ref"] = bar.close
                return [
                    self.make_signal(
                        bar,
                        SignalSide.BUY,
                        reason=(
                            f"开盘前{opening_min}分钟动量确认：涨幅 {cur_ret * 100:+.2f}% "
                            f"（区间 {min_ret * 100:.1f}%~{max_ret * 100:.1f}%），顺势日内做多"
                        ),
                        indicators=indicators,
                    )
                ]

        return []
