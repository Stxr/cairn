"""Five-Pillar Gold Macro All-Weather Strategy with Volatility Overheat Brake & Gemini Decisions Overlay.

Pure, zero-network strategy validated via Cairn's FactorLab & BacktestEngine across 11 years
(2016-2026: Train 2016-2021 QE/low-rate, Valid 2022-2023 Fed hiking, Test 2024-2026 CB/fiscal bull & crash)
on US Gold (`GLD.US`) and A-Share Gold (`518880.SH`, automatically lagging US macro series by 1 calendar day).

Core strictly point-in-time pillars (read via `ctx.state["gold_macro_all_weather"]`):
1. Fed Pivot / Short-Curve Pressure (`tbr_slope <= 0.35%` OR `2Y - EFFR <= 0.25%`):
   Detects aggressive Fed rate-hike cycles before real yields & USD crush gold.
2. 2Y Nominal Yield Shock Guard (`dy2_60d <= 0.25%`):
   Tracks short-end monetary policy repricing without long-end fiscal noise.
3. 10Y-2Y Curve Steepening Guard (`dslope_10_2_60d >= -0.15%`):
   Both bull-steepening (rate cuts) and bear-steepening (fiscal/inflation risk) favor gold;
   only aggressive bear-flattening (hawkish hikes) hurts gold.
4. Forward Inflation Hawk-Trigger Guard (`dt5yifr_60d <= 0.15%`, fallback `dbe10_60d`):
   Sharp spikes in forward inflation expectations force the Fed to turn hawkish.
5. Optional Right-Side Trend (`Close >= SMA(trend_ma_period)`, default 60; set 0 for pure 4-pillar macro).

Risk & Event Modifiers:
- Realized Volatility Overheat Brake (`vol_cap_pct`, default 24%): scales target weight down by
  `vol_cap / RV20` during parabolic blow-off tops (e.g. Jan-Feb 2026 crash).
- Gemini Decision 1 Overlay (`decision_overlay_pct`, default 20%): applies a strictly causal
  +/- overlay based on calibrated FOMC statement & Jin10 macro radar probabilities
  (`rate_hike_risk`, `turned_more_hawkish`, `easing_signal`, `turned_more_dovish`,
  `geopolitical_tail_risk`), triggering immediate review on newly published event dates.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from datetime import datetime, timedelta
from typing import Any, ClassVar

from cairn.core.models import MARKET_TIMEZONES, Bar, Market, Signal, SignalSide
from cairn.strategy.base import BaseStrategy, StrategyContext, StrategyParamSpec, calc_sma


def _index_sorted_series(raw: Any) -> tuple[list[str], list[float]]:
    if not isinstance(raw, dict) or not raw:
        return ([], [])
    items = sorted((str(k)[:10], float(v)) for k, v in raw.items() if v is not None)
    return ([k for k, _ in items], [v for _, v in items])


def _index_sorted_decisions(raw: Any) -> tuple[list[str], list[dict[str, Any]]]:
    if not isinstance(raw, dict) or not raw:
        return ([], [])
    items = sorted((str(k)[:10], dict(v)) for k, v in raw.items() if isinstance(v, dict))
    return ([k for k, _ in items], [v for _, v in items])


def _pit_value(pair: tuple[list[str], list[float]], day_iso: str) -> float | None:
    dates, vals = pair
    if not dates:
        return None
    idx = bisect_right(dates, day_iso) - 1
    if idx < 0:
        return None
    return vals[idx]


def _pit_decision(pair: tuple[list[str], list[dict[str, Any]]], day_iso: str) -> dict[str, Any] | None:
    dates, recs = pair
    if not dates:
        return None
    idx = bisect_right(dates, day_iso) - 1
    if idx < 0:
        return None
    return recs[idx]


class GoldMacroAllWeatherStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "黄金五维宏观+Decision全天候"
    DESCRIPTION: ClassVar[str] = (
        "专为美股黄金 ETF（GLD.US）及跨境黄金设计的零未来函数宏观全天候策略："
        "美联储短端斜率/2Y-DFF 转向信号 + 2Y 利率冲击 + 10Y-2Y 熊平防护 + 5Y5Y 远期通胀逼鹰防护 "
        "+ 右侧 MA60 趋势与 RV20 波动率过热刹车 + Google Gemini Decision 1 鹰鸽概率修正（Overlay ±20%）。"
        "缺少 FRED 或 Decision 缓存时自动降级为纯本地美债版。"
    )
    CATEGORY: ClassVar[str] = "macro"
    SUPPORTS_GRID: ClassVar[bool] = True
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec(
            "tbr_slope_max",
            "短端加息斜率上限(%)",
            "float",
            0.35,
            -0.50,
            1.50,
            0.05,
            "52W−4W 国库券斜率低于该值（或 2Y−DFF ≤ y2_dff_max）时第一支柱亮灯",
        ),
        StrategyParamSpec(
            "y2_dff_max",
            "2Y-联邦基金利差上限(%)",
            "float",
            0.25,
            -1.00,
            1.50,
            0.05,
            "2Y 美债减有效联邦基金利率低于该值（债市定价停止加息/降息）时第一支柱亮灯",
        ),
        StrategyParamSpec(
            "dy2_shock_max",
            "2Y美债60日冲击上限(%)",
            "float",
            0.25,
            -0.25,
            1.00,
            0.05,
            "2年期美债收益率 60 日升幅低于该值时第二支柱亮灯",
        ),
        StrategyParamSpec(
            "dslope_min",
            "10Y-2Y利差60日变动下限(%)",
            "float",
            -0.15,
            -0.80,
            0.50,
            0.05,
            "10Y−2Y 期限利差 60 日变动不低于该值（未剧烈熊平）时第三支柱亮灯",
        ),
        StrategyParamSpec(
            "dt5yifr_max",
            "5Y5Y远期通胀60日升幅上限(%)",
            "float",
            0.15,
            -0.50,
            0.80,
            0.05,
            "5Y5Y 远期通胀预期 60 日变动低于该值（未逼迫美联储转鹰）时第四支柱亮灯；无 FRED 时自动退回 10Y 盈亏平衡通胀",
        ),
        StrategyParamSpec(
            "trend_ma_period",
            "右侧趋势均线周期",
            "int",
            60,
            0,
            250,
            10,
            "第五支柱标的均线周期；设为 0 则退化为纯四维宏观模型",
        ),
        StrategyParamSpec(
            "vol_cap_pct",
            "波动率过热刹车线(%)",
            "float",
            24.0,
            0.0,
            50.0,
            2.0,
            "20日年化波动率超过该阈值时按比例压降仓位，防范抛物线暴跌；设为 0 关闭",
        ),
        StrategyParamSpec(
            "decision_overlay_pct",
            "Decision API鹰鸽修正(%)",
            "float",
            20.0,
            0.0,
            40.0,
            5.0,
            "基于 Gemini Decision 1 识别的 FOMC/金十强鹰或强鸽概率对目标仓位做 ±N% 修正；设为 0 关闭",
        ),
        StrategyParamSpec(
            "rebalance_days",
            "宏观复核周期(日)",
            "int",
            5,
            1,
            20,
            5,
            "每隔 N 个交易日复核调仓（遇新 FOMC/事件决策当日收盘即刻触发复核）",
        ),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        tbr = float(params.get("tbr_slope_max", 0.35))
        y2d = float(params.get("y2_dff_max", 0.25))
        dy2 = float(params.get("dy2_shock_max", 0.25))
        ds = float(params.get("dslope_min", -0.15))
        dt5 = float(params.get("dt5yifr_max", 0.15))
        ma_p = int(params.get("trend_ma_period", 60))
        vc = float(params.get("vol_cap_pct", 24.0))
        dov = float(params.get("decision_overlay_pct", 20.0))
        reb = int(params.get("rebalance_days", 5))
        return (
            -2.0 <= tbr <= 5.0
            and -3.0 <= y2d <= 5.0
            and -2.0 <= dy2 <= 3.0
            and -3.0 <= ds <= 2.0
            and -2.0 <= dt5 <= 2.0
            and ma_p >= 0
            and 0.0 <= vc <= 100.0
            and 0.0 <= dov <= 50.0
            and reb >= 1
        )

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        lower = indicator_name.lower()
        if lower.startswith(("sma_", "ma_")):
            return "main"
        return "sub"

    def _get_indexed_bundle(self, ctx: StrategyContext) -> dict[str, Any] | None:
        cache_key = "_gold_macro_aw_indexed"
        cached = ctx.state.get(cache_key)
        if cached is not None:
            return cached

        raw = ctx.state.get("gold_macro_all_weather") or ctx.state.get("us_macro_all_weather")
        if not isinstance(raw, dict) or not raw:
            return None

        indexed: dict[str, Any] = {
            "tbr": _index_sorted_series(raw.get("tbr_slope_by_date")),
            "y2_dff": _index_sorted_series(raw.get("y2_minus_dff_by_date")),
            "dy2": _index_sorted_series(raw.get("dy2_60d_by_date")),
            "dslope": _index_sorted_series(raw.get("dslope_10_2_60d_by_date")),
            "dt5yifr": _index_sorted_series(raw.get("dt5yifr_60d_by_date")),
            "dbe10": _index_sorted_series(raw.get("dbe10_60d_by_date")),
            "decisions": _index_sorted_decisions(raw.get("decisions_by_date")),
        }
        if not any(indexed[k][0] for k in ("tbr", "y2_dff", "dy2", "dslope", "dt5yifr", "dbe10")):
            return None
        ctx.state[cache_key] = indexed
        return indexed

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        tbr_max = float(self.params.get("tbr_slope_max", 0.35))
        y2_dff_max = float(self.params.get("y2_dff_max", 0.25))
        dy2_max = float(self.params.get("dy2_shock_max", 0.25))
        dslope_min = float(self.params.get("dslope_min", -0.15))
        dt5_max = float(self.params.get("dt5yifr_max", 0.15))
        trend_ma_period = int(self.params.get("trend_ma_period", 60))
        vol_cap_pct = float(self.params.get("vol_cap_pct", 24.0))
        decision_overlay_pct = float(self.params.get("decision_overlay_pct", 20.0))
        rebalance_days = max(1, int(self.params.get("rebalance_days", 5)))

        bundle = self._get_indexed_bundle(ctx)
        if bundle is None:
            return []

        tz = MARKET_TIMEZONES[bar.market]
        local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")
        # Strictly lag US macro data by 1 calendar day when evaluating CN/HK bars (US closes after Asia)
        if bar.market in (Market.CN, Market.HK):
            macro_day = (datetime.strptime(local_day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            macro_day = local_day

        sym_key = f"_gold_macro_aw_state:{self.name}:{bar.symbol.upper()}"
        st: dict[str, Any] = ctx.state.setdefault(
            sym_key,
            {"last_day": None, "day_count": 0, "last_weight": 0.0, "last_decision_date": None},
        )
        if st["last_day"] != local_day:
            st["last_day"] = local_day
            st["day_count"] = int(st["day_count"]) + 1
        day_cnt = int(st["day_count"])

        tbr_val = _pit_value(bundle["tbr"], macro_day)
        y2_dff_val = _pit_value(bundle["y2_dff"], macro_day)
        dy2_val = _pit_value(bundle["dy2"], macro_day)
        dslope_val = _pit_value(bundle["dslope"], macro_day)
        dt5_val = _pit_value(bundle["dt5yifr"], macro_day)
        dbe10_val = _pit_value(bundle["dbe10"], macro_day)
        dec_rec = _pit_decision(bundle["decisions"], macro_day)

        is_new_decision = (
            decision_overlay_pct > 0.0
            and dec_rec is not None
            and dec_rec.get("date") != st["last_decision_date"]
        )
        if is_new_decision and dec_rec is not None:
            st["last_decision_date"] = dec_rec.get("date")

        closes = ctx.closes(bar.symbol)
        sma_val = calc_sma(closes, trend_ma_period) if trend_ma_period > 0 else None

        active_pillars: list[tuple[str, bool]] = []
        if bundle["tbr"][0] or bundle["y2_dff"][0]:
            p1_lit = (tbr_val is not None and tbr_val <= tbr_max) or (
                y2_dff_val is not None and y2_dff_val <= y2_dff_max
            )
            active_pillars.append(("短端加息/转向", p1_lit))
        if bundle["dy2"][0]:
            active_pillars.append(("2Y利率冲击", dy2_val is not None and dy2_val <= dy2_max))
        if bundle["dslope"][0]:
            active_pillars.append(("10Y-2Y利差", dslope_val is not None and dslope_val >= dslope_min))
        if bundle["dt5yifr"][0]:
            active_pillars.append(("5Y5Y远期通胀", dt5_val is not None and dt5_val <= dt5_max))
        elif bundle["dbe10"][0]:
            active_pillars.append(("10Y盈亏通胀", dbe10_val is not None and dbe10_val <= dt5_max))
        if trend_ma_period > 0:
            active_pillars.append((f"MA{trend_ma_period}趋势", sma_val is not None and bar.close >= sma_val))

        if not active_pillars:
            return []

        votes = sum(1 for _, lit in active_pillars if lit)
        denom = len(active_pillars)
        computed_weight = votes / denom

        # Optional Gemini Decision 1 hawk/dove overlay
        decision_tilt = 0.0
        decision_tag = ""
        if decision_overlay_pct > 0.0 and dec_rec is not None:
            step = decision_overlay_pct / 100.0
            hike_p = float(dec_rec.get("rate_hike_risk", 0.0) or 0.0)
            hawk_shift_p = float(dec_rec.get("turned_more_hawkish", 0.0) or 0.0)
            ease_p = float(dec_rec.get("easing_signal", 0.0) or 0.0)
            dov_shift_p = float(dec_rec.get("turned_more_dovish", 0.0) or 0.0)
            geo_p = float(dec_rec.get("geopolitical_tail_risk", 0.0) or 0.0)

            if hike_p >= 0.70 or hawk_shift_p >= 0.70:
                decision_tilt -= step
                decision_tag = f"Decision转鹰({decision_tilt * 100:+.0f}%)"
            elif ease_p >= 0.70 or dov_shift_p >= 0.70:
                decision_tilt += step
                decision_tag = f"Decision转鸽({decision_tilt * 100:+.0f}%)"
            elif geo_p >= 0.75:
                geo_boost = min(0.15, step)
                decision_tilt += geo_boost
                decision_tag = f"Decision地缘避险({decision_tilt * 100:+.0f}%)"

            computed_weight = max(0.0, min(1.0, computed_weight + decision_tilt))

        # Optional 20-day realized annualized volatility overheat brake
        rv20_pct: float | None = None
        if len(closes) >= 21:
            rets = [
                closes[k] / closes[k - 1] - 1.0
                for k in range(len(closes) - 20, len(closes))
                if closes[k - 1] > 0
            ]
            if len(rets) >= 15:
                mu = sum(rets) / len(rets)
                var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
                rv20_pct = math.sqrt(max(0.0, var)) * math.sqrt(252.0) * 100.0
                if vol_cap_pct > 0.0 and rv20_pct > vol_cap_pct:
                    computed_weight *= vol_cap_pct / rv20_pct

        computed_weight = round(max(0.0, min(1.0, computed_weight)), 4)
        prev_weight = float(st["last_weight"])
        should_rebalance = is_new_decision or rebalance_days <= 1 or ((day_cnt - 1) % rebalance_days == 0)
        desired_weight = computed_weight if should_rebalance else prev_weight

        # Micro-churn filter (<4% weight change skipped unless entering from 0% or exiting to 0%)
        if (
            abs(desired_weight - prev_weight) < 0.04
            and not (desired_weight <= 1e-6 and prev_weight > 1e-6)
            and not (prev_weight <= 1e-6 and desired_weight > 1e-6)
        ):
            desired_weight = prev_weight

        snap: dict[str, float | int] = {"TARGET_WEIGHT_PCT": round(desired_weight * 100.0, 1)}
        if tbr_val is not None:
            snap["TBR_SLOPE"] = round(tbr_val, 3)
        if y2_dff_val is not None:
            snap["Y2_MINUS_DFF"] = round(y2_dff_val, 3)
        if dy2_val is not None:
            snap["DY2_60D"] = round(dy2_val, 3)
        if dslope_val is not None:
            snap["DSLOPE_10_2_60D"] = round(dslope_val, 3)
        if dt5_val is not None:
            snap["DT5YIFR_60D"] = round(dt5_val, 3)
        elif dbe10_val is not None:
            snap["DBE10_60D"] = round(dbe10_val, 3)
        if rv20_pct is not None:
            snap["RV20_PCT"] = round(rv20_pct, 1)
        if dec_rec is not None and dec_rec.get("hawk_dove_score") is not None:
            snap["DECISION_SCORE"] = round(float(dec_rec["hawk_dove_score"]), 2)
        if sma_val is not None:
            snap[f"SMA_{trend_ma_period}"] = round(sma_val, 4)
        ctx.record_indicator_snapshot(bar.timestamp, snap)

        if abs(desired_weight - prev_weight) < 1e-6:
            return []

        st["last_weight"] = desired_weight
        side = SignalSide.BUY if desired_weight > prev_weight else SignalSide.SELL
        lit_tags = [name for name, lit in active_pillars if lit]
        score_label = f"{votes}/{denom}亮灯({'+'.join(lit_tags) if lit_tags else '全熄'})"

        extras: list[str] = []
        if decision_tag:
            extras.append(decision_tag)
        if rv20_pct is not None and vol_cap_pct > 0.0 and rv20_pct > vol_cap_pct:
            extras.append(f"波动刹车RV20={rv20_pct:.1f}%")
        extra_str = f" · {' / '.join(extras)}" if extras else ""

        tbr_s = f"{tbr_val:+.2f}%" if tbr_val is not None else "N/A"
        dy2_s = f"{dy2_val:+.2f}%" if dy2_val is not None else "N/A"
        ds_s = f"{dslope_val:+.2f}%" if dslope_val is not None else "N/A"
        inf_v = dt5_val if dt5_val is not None else dbe10_val
        inf_s = f"{inf_v:+.2f}%" if inf_v is not None else "N/A"

        reason = (
            f"黄金宏观全天候 {score_label}{extra_str}：目标仓位 {prev_weight * 100:.0f}% → {desired_weight * 100:.0f}%"
            f"（T-Bill斜率 {tbr_s} · Δ2Y {dy2_s} · Δ10Y-2Y {ds_s} · Δ远期通胀 {inf_s}）"
        )
        ind_payload: dict[str, float | str] = {"score": score_label, "target_weight": desired_weight}
        if tbr_val is not None:
            ind_payload["tbr_slope"] = round(tbr_val, 3)
        if y2_dff_val is not None:
            ind_payload["y2_minus_dff"] = round(y2_dff_val, 3)
        if dy2_val is not None:
            ind_payload["dy2_60d"] = round(dy2_val, 3)
        if dslope_val is not None:
            ind_payload["dslope_10_2_60d"] = round(dslope_val, 3)
        if rv20_pct is not None:
            ind_payload["rv20_pct"] = round(rv20_pct, 1)
        if dec_rec is not None:
            ind_payload["decision_score"] = round(float(dec_rec.get("hawk_dove_score", 2.0)), 2)
            ind_payload["decision_tilt_pct"] = round(decision_tilt * 100.0, 1)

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
