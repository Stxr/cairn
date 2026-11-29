"""Five-Pillar Chinese Macro All-Weather Scorecard Strategy.

Pure, zero-network strategy combining up to 5 orthogonal macroeconomic & liquidity pillars:
1. Valuation Risk Premium (ERP = 100/PE_TTM(CSI300) - CN10Y >= erp_threshold)
2. Money Velocity (M1 YoY 3-month acceleration > 0, publication-lagged to next month 18th)
3. Credit Impulse (12M rolling social financing YoY 3-month acceleration > 0, lagged to next month 18th)
4. Capital Flow / Trend (Top-4 CSI 300 ETF national-team pulse active OR Close > SMA(trend_ma_period))
5. Profit Scissors (CPI YoY - PPI YoY >= scissors_threshold, lagged to next month 15th;
   auto-enabled when `use_scissors_pillar=1` and CPI/PPI archive is present, otherwise degrades cleanly to 4-pillar).

Each enabled pillar votes equally for target equity weight (0/20/40/60/80/100% in 5-pillar mode,
or 0/25/50/75/100% in 4-pillar mode), with a hard risk-off exit to 0% when severe 300ETF net redemption
(`<= severe_outflow_pct`) fires.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import Any, ClassVar

from cairn.core.models import MARKET_TIMEZONES, Bar, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_sma


def _index_sorted_series(raw: Any) -> tuple[list[str], list[float]]:
    if not isinstance(raw, dict) or not raw:
        return ([], [])
    items = sorted((str(k)[:10], float(v)) for k, v in raw.items() if v is not None)
    return ([k for k, _ in items], [v for _, v in items])


def _pit_value(pair: tuple[list[str], list[float]], local_day: str) -> tuple[int, float | None]:
    dates, vals = pair
    if not dates:
        return (-1, None)
    idx = bisect_right(dates, local_day) - 1
    if idx < 0:
        return (-1, None)
    return (idx, vals[idx])


class MacroAllWeatherStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "五维宏观全天候打分卡"
    DESCRIPTION: ClassVar[str] = (
        "五维正交中国宏观经济全天候择时模型：股债性价比 ERP（估值赔率）+ M1同比3个月拐头（货币活性）"
        "+ 社融信用脉冲（信用周期）+ 300ETF 国家队资金流/MA60趋势（场内资金）"
        "+ CPI-PPI 盈利剪刀差（中下游盈利周期，次月15日滞后生效），等权投票决定仓位（0~100%），"
        "严格零未来函数，遇 300ETF 猛卖强制清仓风控；缺少 CPI/PPI 数据时自动兼容退化为四维模型。"
    )
    CATEGORY: ClassVar[str] = "macro"
    SUPPORTS_GRID: ClassVar[bool] = True
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec(
            "erp_threshold",
            "ERP 赔率门槛(%)",
            "float",
            5.0,
            2.0,
            8.0,
            0.5,
            "沪深300 股债性价比（1/PE_TTM − 10Y国债）达到该百分点时估值支柱亮灯",
        ),
        StrategyParamSpec(
            "trend_ma_period",
            "右侧均线周期",
            "int",
            60,
            0,
            250,
            10,
            "第四支柱（资金/趋势）的标的均线过滤周期；设为 0 则第四支柱仅看国家队脉冲",
        ),
        StrategyParamSpec(
            "use_flow_pillar",
            "启用资金/趋势支柱",
            "int",
            1,
            0,
            1,
            1,
            "1 = 启用 300ETF 国家队/MA 趋势支柱；0 = 仅使用纯宏观经济指标",
        ),
        StrategyParamSpec(
            "use_scissors_pillar",
            "启用CPI-PPI盈利支柱",
            "int",
            1,
            0,
            1,
            1,
            "1 = 启用第五支柱（CPI-PPI 剪刀差，中下游利润扩张/货币宽松信号）；0 = 关闭（回到四维模型）",
        ),
        StrategyParamSpec(
            "scissors_threshold",
            "CPI-PPI 剪刀差门槛(%)",
            "float",
            0.0,
            -3.0,
            3.0,
            0.5,
            "CPI同比 − PPI同比 达到该百分点时盈利周期支柱亮灯（默认 0.0 零调参经济学分界点）",
        ),
        StrategyParamSpec(
            "delta_window",
            "300ETF变动窗口(日)",
            "int",
            20,
            5,
            60,
            5,
            "300ETF 占流通市值比变动回溯交易日数",
        ),
        StrategyParamSpec(
            "buy_delta_pct",
            "脉冲买入门槛(%)",
            "float",
            0.15,
            0.05,
            0.50,
            0.05,
            "300ETF 占比窗口升幅达到该阈值时激活国家队脉冲护航",
        ),
        StrategyParamSpec(
            "exit_delta_pct",
            "脉冲撤离门槛(%)",
            "float",
            -0.10,
            -0.40,
            -0.02,
            0.02,
            "300ETF 占比窗口回落跌破该阈值时结束脉冲护航",
        ),
        StrategyParamSpec(
            "severe_outflow_pct",
            "猛卖清仓门槛(%)",
            "float",
            -0.15,
            -0.50,
            -0.05,
            0.05,
            "300ETF 占比剧烈收缩跌破该阈值时强制清仓至 0% 逃顶",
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
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        erp_th = float(params.get("erp_threshold", 5.0))
        ma_p = int(params.get("trend_ma_period", 60))
        ufp = int(params.get("use_flow_pillar", 1))
        usp = int(params.get("use_scissors_pillar", 1))
        sc_th = float(params.get("scissors_threshold", 0.0))
        dw = int(params.get("delta_window", 20))
        buy_d = float(params.get("buy_delta_pct", 0.15))
        exit_d = float(params.get("exit_delta_pct", -0.10))
        sev_d = float(params.get("severe_outflow_pct", -0.15))
        hold = int(params.get("hold_days", 240))
        return (
            0.0 <= erp_th <= 15.0
            and ma_p >= 0
            and ufp in (0, 1)
            and usp in (0, 1)
            and -10.0 <= sc_th <= 10.0
            and dw >= 2
            and buy_d > 0.0
            and exit_d < 0.0
            and sev_d <= exit_d
            and hold >= 5
        )

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        lower = indicator_name.lower()
        if lower.startswith(("sma_", "ma_")):
            return "main"
        return "sub"

    def _get_indexed_bundle(self, ctx: StrategyContext) -> dict[str, tuple[list[str], list[float]]] | None:
        cache_key = "_macro_aw_indexed"
        cached = ctx.state.get(cache_key)
        if cached is not None:
            return cached

        raw = ctx.state.get("macro_all_weather")
        if not isinstance(raw, dict) or not raw:
            return None

        indexed = {
            "erp": _index_sorted_series(raw.get("erp_by_date")),
            "m1": _index_sorted_series(raw.get("m1_accel_by_date")),
            "credit": _index_sorted_series(raw.get("credit_impulse_by_date")),
            "ratio": _index_sorted_series(raw.get("csi300_ratio_by_date")),
            "scissors": _index_sorted_series(raw.get("cpi_ppi_scissors_by_date")),
        }
        if not indexed["erp"][0] and not indexed["m1"][0] and not indexed["credit"][0]:
            return None
        ctx.state[cache_key] = indexed
        return indexed

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        erp_th = float(self.params.get("erp_threshold", 5.0))
        trend_ma_period = int(self.params.get("trend_ma_period", 60))
        use_flow_pillar = int(self.params.get("use_flow_pillar", 1)) == 1
        use_scissors_req = int(self.params.get("use_scissors_pillar", 1)) == 1
        scissors_th = float(self.params.get("scissors_threshold", 0.0))
        delta_window = int(self.params.get("delta_window", 20))
        buy_delta = float(self.params.get("buy_delta_pct", 0.15))
        exit_delta = float(self.params.get("exit_delta_pct", -0.10))
        severe_outflow = float(self.params.get("severe_outflow_pct", -0.15))
        hold_days = int(self.params.get("hold_days", 240))

        bundle = self._get_indexed_bundle(ctx)
        if bundle is None:
            return []

        tz = MARKET_TIMEZONES[bar.market]
        local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

        _, erp_val = _pit_value(bundle["erp"], local_day)
        _, m1_acc = _pit_value(bundle["m1"], local_day)
        _, cred_imp = _pit_value(bundle["credit"], local_day)
        _, scissors_val = _pit_value(bundle["scissors"], local_day)
        use_scissors_pillar = use_scissors_req and bool(bundle["scissors"][0])
        rat_idx, ratio_now = _pit_value(bundle["ratio"], local_day)
        delta_val: float | None = None
        if rat_idx >= delta_window and ratio_now is not None:
            delta_val = ratio_now - bundle["ratio"][1][rat_idx - delta_window]

        sym_key = f"_macro_aw_state:{self.name}:{bar.symbol.upper()}"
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
        severe_exit = use_flow_pillar and delta_val is not None and delta_val <= severe_outflow

        closes = ctx.closes(bar.symbol)
        sma_val = calc_sma(closes, trend_ma_period) if trend_ma_period > 0 else None
        trend_active = sma_val is not None and bar.close > sma_val

        v_erp = 1 if (erp_val is not None and erp_val >= erp_th) else 0
        v_m1 = 1 if (m1_acc is not None and m1_acc > 0.0) else 0
        v_cred = 1 if (cred_imp is not None and cred_imp > 0.0) else 0
        v_flow = 1 if (pulse_active or trend_active) else 0
        v_scissors = 1 if (scissors_val is not None and scissors_val >= scissors_th) else 0

        denom = 3 + (1 if use_flow_pillar else 0) + (1 if use_scissors_pillar else 0)
        if severe_exit:
            desired_weight = 0.0
            active_tags = ["猛卖清仓风控"]
            score_label = f"0/{denom} (风控清仓)"
        else:
            votes = (
                v_erp
                + v_m1
                + v_cred
                + (v_flow if use_flow_pillar else 0)
                + (v_scissors if use_scissors_pillar else 0)
            )
            desired_weight = round(votes / denom, 4)
            active_tags = []
            if v_erp:
                active_tags.append("ERP估值")
            if v_m1:
                active_tags.append("M1活钱")
            if v_cred:
                active_tags.append("社融脉冲")
            if use_flow_pillar and v_flow:
                active_tags.append("国家队/趋势")
            if use_scissors_pillar and v_scissors:
                active_tags.append("CPI-PPI盈利")
            score_label = f"{votes}/{denom}亮灯({'+'.join(active_tags) if active_tags else '全熄'})"

        if is_new_day and hold_rem > 0:
            st["hold_remaining"] = hold_rem - 1
        else:
            st["hold_remaining"] = hold_rem

        snap: dict[str, float | int] = {
            "TARGET_WEIGHT_PCT": round(desired_weight * 100.0, 1),
        }
        if erp_val is not None:
            snap["ERP_PCT"] = round(erp_val, 2)
        if m1_acc is not None:
            snap["M1_ACCEL_3M"] = round(m1_acc, 2)
        if cred_imp is not None:
            snap["CREDIT_IMPULSE"] = round(cred_imp, 2)
        if scissors_val is not None:
            snap["CPI_PPI_SCISSORS"] = round(scissors_val, 2)
        if sma_val is not None:
            snap[f"SMA_{trend_ma_period}"] = round(sma_val, 4)
        ctx.record_indicator_snapshot(bar.timestamp, snap)

        prev_weight = float(st["last_weight"])
        if abs(desired_weight - prev_weight) < 1e-6:
            return []

        st["last_weight"] = desired_weight
        side = SignalSide.BUY if desired_weight > prev_weight else SignalSide.SELL
        erp_s = f"{erp_val:.2f}%" if erp_val is not None else "N/A"
        m1_s = f"{m1_acc:+.2f}%" if m1_acc is not None else "N/A"
        cr_s = f"{cred_imp:+.2f}%" if cred_imp is not None else "N/A"
        sc_part = f" · CPI-PPI {scissors_val:+.2f}%" if (use_scissors_pillar and scissors_val is not None) else ""
        reason = (
            f"宏观全天候 {score_label}：目标仓位 {prev_weight * 100:.0f}% → {desired_weight * 100:.0f}%"
            f"（ERP {erp_s} · M1加速 {m1_s} · 社融脉冲 {cr_s}{sc_part}）"
        )
        ind_payload: dict[str, float | str] = {
            "score": score_label,
            "target_weight": desired_weight,
        }
        if erp_val is not None:
            ind_payload["erp_pct"] = round(erp_val, 2)
        if m1_acc is not None:
            ind_payload["m1_accel_3m"] = round(m1_acc, 2)
        if cred_imp is not None:
            ind_payload["credit_impulse"] = round(cred_imp, 2)
        if scissors_val is not None:
            ind_payload["cpi_ppi_scissors"] = round(scissors_val, 2)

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
