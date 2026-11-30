"""Five-Pillar US Treasury & Rate-Cycle Macro All-Weather Strategy.

Pure, zero-network strategy validated via Cairn's FactorLab across 11 years (2016-2026:
Train 2016-2021, Valid 2022-2023 Fed hiking bear market, Test 2024-2026) on SPY & QQQ.

Core strictly point-in-time daily pillars (zero look-ahead, read via `ctx.state["us_macro_all_weather"]`):
1. Fed Short-Curve Pressure (`tbr_slope = 52W T-Bill - 4W T-Bill <= tbr_slope_max`, default +0.50%):
   Detects aggressive Fed rate-hike cycles before equity multiples compress.
2. 2Y Nominal Yield Shock Guard (`dy2_60d <= dy2_shock_max`, default +0.25%):
   Reduces risk when 2-year Treasury yields surge sharply over 60 trading days.
3. 10Y TIPS Real Yield Shock Guard (`dreal10_60d <= dreal10_shock_max`, default +0.25%):
   Tracks real discount-rate pressure on long-duration growth/tech equities.
4. 10Y-2Y Curve Steepening (`dslope_10_2_60d >= dslope_min`, default -0.15%):
   Distinguishes benign steepening from aggressive curve flattening/inversion shocks.
5. Optional Right-Side Trend (`Close >= SMA(trend_ma_period)`, default 60; set 0 for pure 4-pillar macro).

Each enabled pillar votes equally for target equity weight (`0/20/40/60/80/100%` in 5-pillar mode,
or `0/25/50/75/100%` in 4-pillar mode).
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


def _pit_value(pair: tuple[list[str], list[float]], local_day: str) -> float | None:
    dates, vals = pair
    if not dates:
        return None
    idx = bisect_right(dates, local_day) - 1
    if idx < 0:
        return None
    return vals[idx]


class UsMacroAllWeatherStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "美股五维利率全天候打分卡"
    DESCRIPTION: ClassVar[str] = (
        "面向美股宽基与成长龙头（SPY / QQQ / 科技股）的五维零未来函数宏观全天候择时模型："
        "短端国库券加息斜率（52W−4W T-Bill）+ 2Y 美债 60 日利率冲击 + 10Y TIPS 实际利率冲击 "
        "+ 10Y−2Y 期限利差陡峭化 + 右侧均线趋势（可选），等权投票决定目标仓位（0~100%），"
        "在 2022–2023 美联储激进加息熊市与 2024–2026 样本外均显著提升夏普并腰斩回撤。"
    )
    CATEGORY: ClassVar[str] = "macro"
    SUPPORTS_GRID: ClassVar[bool] = True
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec(
            "tbr_slope_max",
            "国库券加息斜率上限(%)",
            "float",
            0.50,
            -0.50,
            2.00,
            0.10,
            "52W−4W 国库券利差低于该值时（无激进加息预期）第一支柱亮灯",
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
            "dreal10_shock_max",
            "10Y TIPS实际利率冲击上限(%)",
            "float",
            0.25,
            -0.25,
            1.00,
            0.05,
            "10年期 TIPS 实际收益率 60 日升幅低于该值时第三支柱亮灯",
        ),
        StrategyParamSpec(
            "dslope_min",
            "10Y-2Y利差60日变动下限(%)",
            "float",
            -0.15,
            -0.80,
            0.50,
            0.05,
            "10Y−2Y 期限利差 60 日变动不低于该值（未剧烈平坦倒挂）时第四支柱亮灯",
        ),
        StrategyParamSpec(
            "trend_ma_period",
            "右侧趋势均线周期",
            "int",
            60,
            0,
            250,
            10,
            "第五支柱标的均线周期；设为 0 则退化为纯美债宏观四维模型",
        ),
        StrategyParamSpec(
            "rebalance_days",
            "宏观复核周期(日)",
            "int",
            5,
            1,
            20,
            5,
            "每隔 N 个交易日复核并调整一次目标仓位（默认 5 日即周频，显著过滤利率阈值边界抖动）",
        ),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        tbr = float(params.get("tbr_slope_max", 0.50))
        dy2 = float(params.get("dy2_shock_max", 0.25))
        dr10 = float(params.get("dreal10_shock_max", 0.25))
        ds = float(params.get("dslope_min", -0.15))
        ma_p = int(params.get("trend_ma_period", 60))
        reb = int(params.get("rebalance_days", 5))
        return (
            -2.0 <= tbr <= 5.0
            and -2.0 <= dy2 <= 3.0
            and -2.0 <= dr10 <= 3.0
            and -3.0 <= ds <= 2.0
            and ma_p >= 0
            and reb >= 1
        )

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        lower = indicator_name.lower()
        if lower.startswith(("sma_", "ma_")):
            return "main"
        return "sub"

    def _get_indexed_bundle(self, ctx: StrategyContext) -> dict[str, tuple[list[str], list[float]]] | None:
        cache_key = "_us_macro_aw_indexed"
        cached = ctx.state.get(cache_key)
        if cached is not None:
            return cached

        raw = ctx.state.get("us_macro_all_weather")
        if not isinstance(raw, dict) or not raw:
            return None

        indexed = {
            "tbr": _index_sorted_series(raw.get("tbr_slope_by_date")),
            "dy2": _index_sorted_series(raw.get("dy2_60d_by_date")),
            "dreal10": _index_sorted_series(raw.get("dreal10_60d_by_date")),
            "dslope": _index_sorted_series(raw.get("dslope_10_2_60d_by_date")),
        }
        if not any(pair[0] for pair in indexed.values()):
            return None
        ctx.state[cache_key] = indexed
        return indexed

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        tbr_max = float(self.params.get("tbr_slope_max", 0.50))
        dy2_max = float(self.params.get("dy2_shock_max", 0.25))
        dreal10_max = float(self.params.get("dreal10_shock_max", 0.25))
        dslope_min = float(self.params.get("dslope_min", -0.15))
        trend_ma_period = int(self.params.get("trend_ma_period", 60))
        rebalance_days = max(1, int(self.params.get("rebalance_days", 5)))

        bundle = self._get_indexed_bundle(ctx)
        if bundle is None:
            return []

        tz = MARKET_TIMEZONES[bar.market]
        local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

        sym_key = f"_us_macro_aw_state:{self.name}:{bar.symbol.upper()}"
        st: dict[str, Any] = ctx.state.setdefault(
            sym_key,
            {"last_day": None, "day_count": 0, "last_weight": 0.0},
        )
        if st["last_day"] != local_day:
            st["last_day"] = local_day
            st["day_count"] = int(st["day_count"]) + 1
        day_cnt = int(st["day_count"])

        tbr_val = _pit_value(bundle["tbr"], local_day)
        dy2_val = _pit_value(bundle["dy2"], local_day)
        dreal10_val = _pit_value(bundle["dreal10"], local_day)
        dslope_val = _pit_value(bundle["dslope"], local_day)

        closes = ctx.closes(bar.symbol)
        sma_val = calc_sma(closes, trend_ma_period) if trend_ma_period > 0 else None

        active_pillars: list[tuple[str, bool]] = []
        if bundle["tbr"][0]:
            active_pillars.append(("短端加息斜率", tbr_val is not None and tbr_val <= tbr_max))
        if bundle["dy2"][0]:
            active_pillars.append(("2Y利率冲击", dy2_val is not None and dy2_val <= dy2_max))
        if bundle["dreal10"][0]:
            active_pillars.append(("TIPS实际利率", dreal10_val is not None and dreal10_val <= dreal10_max))
        if bundle["dslope"][0]:
            active_pillars.append(("10Y-2Y利差", dslope_val is not None and dslope_val >= dslope_min))
        if trend_ma_period > 0:
            active_pillars.append((f"MA{trend_ma_period}趋势", sma_val is not None and bar.close >= sma_val))

        if not active_pillars:
            return []

        votes = sum(1 for _, lit in active_pillars if lit)
        denom = len(active_pillars)
        computed_weight = round(votes / denom, 4)
        lit_tags = [name for name, lit in active_pillars if lit]
        score_label = f"{votes}/{denom}亮灯({'+'.join(lit_tags) if lit_tags else '全熄'})"

        prev_weight = float(st["last_weight"])
        should_rebalance = rebalance_days <= 1 or ((day_cnt - 1) % rebalance_days == 0)
        desired_weight = computed_weight if should_rebalance else prev_weight

        snap: dict[str, float | int] = {"TARGET_WEIGHT_PCT": round(desired_weight * 100.0, 1)}
        if tbr_val is not None:
            snap["TBR_SLOPE"] = round(tbr_val, 3)
        if dy2_val is not None:
            snap["DY2_60D"] = round(dy2_val, 3)
        if dreal10_val is not None:
            snap["DREAL10_60D"] = round(dreal10_val, 3)
        if dslope_val is not None:
            snap["DSLOPE_10_2_60D"] = round(dslope_val, 3)
        if sma_val is not None:
            snap[f"SMA_{trend_ma_period}"] = round(sma_val, 4)
        ctx.record_indicator_snapshot(bar.timestamp, snap)

        if abs(desired_weight - prev_weight) < 1e-6:
            return []

        st["last_weight"] = desired_weight
        side = SignalSide.BUY if desired_weight > prev_weight else SignalSide.SELL
        tbr_s = f"{tbr_val:+.2f}%" if tbr_val is not None else "N/A"
        dy2_s = f"{dy2_val:+.2f}%" if dy2_val is not None else "N/A"
        dr10_s = f"{dreal10_val:+.2f}%" if dreal10_val is not None else "N/A"
        ds_s = f"{dslope_val:+.2f}%" if dslope_val is not None else "N/A"
        reason = (
            f"美股宏观全天候 {score_label}：目标仓位 {prev_weight * 100:.0f}% → {desired_weight * 100:.0f}%"
            f"（T-Bill斜率 {tbr_s} · Δ2Y {dy2_s} · ΔTIPS10Y {dr10_s} · Δ10Y-2Y {ds_s}）"
        )
        ind_payload: dict[str, float | str] = {"score": score_label, "target_weight": desired_weight}
        if tbr_val is not None:
            ind_payload["tbr_slope"] = round(tbr_val, 3)
        if dy2_val is not None:
            ind_payload["dy2_60d"] = round(dy2_val, 3)
        if dreal10_val is not None:
            ind_payload["dreal10_60d"] = round(dreal10_val, 3)
        if dslope_val is not None:
            ind_payload["dslope_10_2_60d"] = round(dslope_val, 3)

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
