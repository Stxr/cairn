"""Cross-Asset Flagship ETF Rotation Strategy (R^2-Weighted Slope + Anti-Premium + MA60 Safe Haven).

Pure, zero-network strategy validated across 10-year CN-listed flagship cross-asset ETFs
(CSI300, SSE50, CSI500, CSI1000, ChiNext, Dividend, Gold, Treasury Bond, Nasdaq, CQQQ).

Core alpha formula (strictly causal on bar `t` close -> executed on `t+1` open):
  Score_i = CS_Z(R^2 * AnnualizedLogSlope(25d)) - prem_penalty * CS_Z(max(0, PremZ60_i))

Portfolio rules (`DYNAMIC_PORTFOLIO_ALLOCATION = True`):
- Rebalances every `rebalance_days` trading days across all assets visible in `_portfolio_contexts`.
- Selects the top `top_k` assets by `Score_i`.
- Applies absolute trend risk-off gate: if a selected asset is below `SMA(trend_ma_period)` (or has
  non-positive R^2 slope when `trend_ma_period == 0`), its slot rotates into `safe_haven_symbol`
  (default `511010.SH` if present in the basket, otherwise idle cash).
- Optionally sizes weights inversely proportional to 20-day realized volatility (`inv_vol_weight=1`).
- When executed on a single symbol (without `_portfolio_contexts`), cleanly degrades to single-asset
  `R^2 * Slope > 0` & `Close > MA` trend timing.
"""

from __future__ import annotations

import math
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

DEFAULT_SAFE_HAVEN_SYMBOL = "511010.SH"


def calc_r2_slope(closes: list[float], window: int = 25) -> float | None:
    """Annualized log-price OLS slope multiplied by R^2 (measures smooth directional trend quality)."""
    if window < 5 or len(closes) < window:
        return None
    seg = closes[-window:]
    if any(c <= 0.0 or not math.isfinite(c) for c in seg):
        return None
    ys = [math.log(c) for c in seg]
    mx = (window - 1) / 2.0
    my = sum(ys) / window
    vx = sum((i - mx) ** 2 for i in range(window))
    cov = sum((i - mx) * (y - my) for i, y in enumerate(ys))
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return 0.0
    slope = cov / vx
    r2 = (cov * cov) / (vx * vy)
    # Cap exponent to guard against extreme synthetic spikes
    ann_exp = max(-5.0, min(5.0, slope * 242.0))
    return (math.exp(ann_exp) - 1.0) * r2


def calc_realized_vol(closes: list[float], window: int = 20) -> float | None:
    """Sample standard deviation of trailing daily simple returns."""
    if window < 3 or len(closes) < window + 1:
        return None
    seg = closes[-(window + 1) :]
    rets: list[float] = []
    for i in range(1, len(seg)):
        if seg[i - 1] <= 0.0:
            return None
        rets.append(seg[i] / seg[i - 1] - 1.0)
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / max(1, len(rets) - 1)
    return math.sqrt(max(0.0, var))


def _cs_zscore_map(values: dict[str, float], clip: float = 3.0) -> dict[str, float]:
    """Pure-Python cross-sectional Z-score over a symbol -> float mapping."""
    if len(values) < 2:
        return {k: 0.0 for k in values}
    vals = list(values.values())
    mu = sum(vals) / len(vals)
    var = sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)
    sd = math.sqrt(max(0.0, var))
    if sd <= 1e-12:
        return {k: 0.0 for k in values}
    return {k: max(-clip, min(clip, (v - mu) / sd)) for k, v in values.items()}


def _pit_premium_zscore(
    prem_series: tuple[list[str], list[float]] | None,
    local_day: str,
    short_window: int = 5,
    z_window: int = 60,
) -> float | None:
    """Strictly causal 5d-mean ETF secondary-market premium 60d Z-score up to `local_day`."""
    if not prem_series:
        return None
    dates, vals = prem_series
    if not dates:
        return None
    idx = bisect_right(dates, local_day) - 1
    if idx < max(short_window, 15):
        return None
    lo = max(0, idx - z_window + 1)
    win = vals[lo : idx + 1]
    if len(win) < 15:
        return None
    recent = win[-short_window:]
    cur_avg = sum(recent) / len(recent)
    mu = sum(win) / len(win)
    var = sum((v - mu) ** 2 for v in win) / max(1, len(win) - 1)
    sd = math.sqrt(max(0.0, var))
    if sd <= 1e-9:
        return 0.0
    return max(-4.0, min(4.0, (cur_avg - mu) / sd))


class CrossAssetEtfRotationStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "跨资产 ETF 抗溢价动量轮动"
    DESCRIPTION: ClassVar[str] = (
        "基于 R² 加权对数斜率（平滑趋势质量）叠加 ETF 二级市场正向溢价 Z-Score 惩罚的跨资产轮动策略，"
        "默认每 10 个交易日横截面精选排名前 2 的强势资产，跌破 MA60 自动切入避险国债 ETF（511010.SH）或现金，"
        "并支持 20 日逆波动率加权；单标的回测时自动切换为 R² 趋势择时模式。"
    )
    CATEGORY: ClassVar[str] = "macro"
    SUPPORTS_GRID: ClassVar[bool] = True
    DYNAMIC_PORTFOLIO_ALLOCATION: ClassVar[bool] = True
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec(
            "slope_window",
            "R²斜率窗口(日)",
            "int",
            25,
            10,
            60,
            5,
            "计算对数价格线性回归斜率与拟合优度 R² 的回溯交易日数",
        ),
        StrategyParamSpec(
            "top_k",
            "精选持仓个数",
            "int",
            2,
            1,
            5,
            1,
            "多资产轮动时每次持有的排名前 K 只 ETF 数量",
        ),
        StrategyParamSpec(
            "rebalance_days",
            "轮动调仓周期(日)",
            "int",
            10,
            5,
            30,
            5,
            "横截面重新排名并调整目标仓位的交易日间隔",
        ),
        StrategyParamSpec(
            "trend_ma_period",
            "绝对趋势均线(日)",
            "int",
            60,
            0,
            120,
            10,
            "入选 ETF 若跌破该均线则该槽位切入避险国债或现金；设为 0 则仅要求 R²斜率 > 0",
        ),
        StrategyParamSpec(
            "prem_penalty",
            "高溢价惩罚系数",
            "float",
            0.30,
            0.0,
            1.0,
            0.1,
            "对 ETF 二级市场正向溢价 60 日 Z-Score 的惩罚权重（避开跨境高溢价接盘）",
        ),
        StrategyParamSpec(
            "inv_vol_weight",
            "启用逆波动率加权",
            "int",
            1,
            0,
            1,
            1,
            "1 = 按 20 日波动率倒数分配仓位（风险均衡）；0 = 等权分配",
        ),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        sw = int(params.get("slope_window", 25))
        tk = int(params.get("top_k", 2))
        rd = int(params.get("rebalance_days", 10))
        ma = int(params.get("trend_ma_period", 60))
        pp = float(params.get("prem_penalty", 0.30))
        iv = int(params.get("inv_vol_weight", 1))
        return sw >= 5 and tk >= 1 and rd >= 1 and ma >= 0 and 0.0 <= pp <= 2.0 and iv in (0, 1)

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        lower = indicator_name.lower()
        if lower.startswith(("sma_", "ma_")):
            return "main"
        return "sub"

    def _get_indexed_premiums(self, ctx: StrategyContext) -> dict[str, tuple[list[str], list[float]]]:
        cache_key = "_etf_prem_indexed"
        cached = ctx.state.get(cache_key)
        if isinstance(cached, dict):
            return cached
        raw = ctx.state.get("etf_premium_by_symbol")
        indexed: dict[str, tuple[list[str], list[float]]] = {}
        if isinstance(raw, dict):
            for sym, series in raw.items():
                if isinstance(series, dict) and series:
                    items = sorted((str(k)[:10], float(v)) for k, v in series.items() if v is not None)
                    indexed[sym.upper()] = ([k for k, _ in items], [v for _, v in items])
        ctx.state[cache_key] = indexed
        return indexed

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        slope_window = int(self.params.get("slope_window", 25))
        top_k = int(self.params.get("top_k", 2))
        rebalance_days = int(self.params.get("rebalance_days", 10))
        trend_ma_period = int(self.params.get("trend_ma_period", 60))
        prem_penalty = float(self.params.get("prem_penalty", 0.30))
        inv_vol_weight = int(self.params.get("inv_vol_weight", 1)) == 1
        safe_haven = str(self.params.get("safe_haven_symbol", DEFAULT_SAFE_HAVEN_SYMBOL)).upper().strip()

        sym = bar.symbol.upper()
        tz = _MARKET_TZ[bar.market]
        local_day = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

        closes = ctx.closes(sym)
        r2_slope = calc_r2_slope(closes, slope_window)
        ma_val = calc_sma(closes, trend_ma_period) if trend_ma_period > 0 else None
        prem_index = self._get_indexed_premiums(ctx)
        prem_z = _pit_premium_zscore(prem_index.get(sym), local_day)

        snap: dict[str, float | int] = {}
        if r2_slope is not None:
            snap["R2_SLOPE"] = round(r2_slope, 4)
        if ma_val is not None:
            snap[f"SMA_{trend_ma_period}"] = round(ma_val, 4)
        if prem_z is not None:
            snap["PREM_Z60"] = round(prem_z, 2)

        port_contexts = ctx.state.get("_portfolio_contexts")
        is_portfolio_mode = isinstance(port_contexts, dict) and len(port_contexts) >= 2

        if not is_portfolio_mode:
            # Single-asset fallback: smooth trend timing with anti-bubble premium cap
            desired_weight = 0.0
            if r2_slope is not None:
                trend_ok = (ma_val is not None and bar.close > ma_val) if trend_ma_period > 0 else (r2_slope > 0.0)
                prem_ok = prem_z is None or prem_z < 2.5
                if r2_slope > 0.0 and trend_ok and prem_ok:
                    desired_weight = 1.0
            snap["TARGET_WEIGHT_PCT"] = round(desired_weight * 100.0, 1)
            ctx.record_indicator_snapshot(bar.timestamp, snap)

            st_key = f"_rot_single:{self.name}:{sym}"
            prev_w = float(ctx.state.get(st_key, 0.0))
            if abs(desired_weight - prev_w) < 1e-6:
                return []
            ctx.state[st_key] = desired_weight
            side = SignalSide.BUY if desired_weight > prev_w else SignalSide.SELL
            r2_s = f"{r2_slope:+.3f}" if r2_slope is not None else "N/A"
            pz_s = f"{prem_z:+.2f}" if prem_z is not None else "N/A"
            reason = (
                f"跨资产动量单标的择时：目标仓位 {prev_w * 100:.0f}% → {desired_weight * 100:.0f}%"
                f"（R²斜率 {r2_s} · 溢价Z {pz_s}）"
            )
            return [
                self.make_signal(
                    bar,
                    side,
                    reason=reason,
                    indicators={"r2_slope": round(r2_slope or 0.0, 4), "target_weight": desired_weight},
                    strength=max(0.1, abs(desired_weight - prev_w)),
                    target_weight=desired_weight,
                )
            ]

        # Multi-asset dynamic rotation mode (computed once per trade day in shared state)
        shared: dict[str, Any] = ctx.state.setdefault("_portfolio_shared", {})
        rot_state: dict[str, Any] = shared.setdefault(
            f"rot:{self.name}",
            {
                "last_day": None,
                "day_count": 0,
                "weights": {},
                "scores": {},
                "reasons": {},
                "emitted_weights": {},
            },
        )

        if rot_state["last_day"] != local_day:
            rot_state["last_day"] = local_day
            rot_state["day_count"] = int(rot_state["day_count"]) + 1
            day_cnt = int(rot_state["day_count"])

            # Compute scores across all basket assets with sufficient history
            r2_map: dict[str, float] = {}
            prem_pos_map: dict[str, float] = {}
            vol_map: dict[str, float] = {}
            ma_ok_map: dict[str, bool] = {}

            for asset_sym, asset_ctx in port_contexts.items():
                a_closes = asset_ctx.closes(asset_sym)
                if not a_closes:
                    continue
                s_val = calc_r2_slope(a_closes, slope_window)
                if s_val is None:
                    continue
                r2_map[asset_sym] = s_val
                a_vol = calc_realized_vol(a_closes, 20)
                if a_vol is not None and a_vol > 1e-4:
                    vol_map[asset_sym] = a_vol
                if trend_ma_period > 0:
                    a_ma = calc_sma(a_closes, trend_ma_period)
                    ma_ok_map[asset_sym] = a_ma is not None and a_closes[-1] >= a_ma
                else:
                    ma_ok_map[asset_sym] = s_val > 0.0
                a_pz = _pit_premium_zscore(prem_index.get(asset_sym), local_day)
                if a_pz is not None:
                    prem_pos_map[asset_sym] = max(0.0, a_pz)

            if len(r2_map) >= 2:
                z_r2 = _cs_zscore_map(r2_map)
                z_prem = _cs_zscore_map(prem_pos_map) if (prem_penalty > 0.0 and len(prem_pos_map) >= 2) else {}
                scores: dict[str, float] = {
                    s_code: z_r2[s_code] - prem_penalty * z_prem.get(s_code, 0.0)
                    for s_code in r2_map
                }
                rot_state["scores"] = scores

                should_rebalance = (not rot_state["weights"]) or ((day_cnt - 1) % rebalance_days == 0)
                if should_rebalance:
                    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
                    picks = ranked[: min(top_k, len(ranked))]

                    raw_w: dict[str, float] = {}
                    slot_reasons: dict[str, list[str]] = {}
                    for rank_idx, (pick_sym, pick_score) in enumerate(picks, start=1):
                        if ma_ok_map.get(pick_sym, False):
                            tgt = pick_sym
                            tag = f"入选第{rank_idx}名(Score {pick_score:+.2f}, R²斜率 {r2_map[pick_sym]:+.2f})"
                        elif safe_haven in port_contexts:
                            tgt = safe_haven
                            tag = f"承接{pick_sym}跌破MA{trend_ma_period}避险仓位"
                        else:
                            # Hold idle cash if safe haven ETF is not in the basket
                            continue
                        w_unit = (1.0 / vol_map[tgt]) if (inv_vol_weight and tgt in vol_map) else 1.0
                        raw_w[tgt] = raw_w.get(tgt, 0.0) + w_unit
                        slot_reasons.setdefault(tgt, []).append(tag)

                    tot_raw = sum(raw_w.values())
                    new_weights: dict[str, float] = {s_code: 0.0 for s_code in port_contexts}
                    new_reasons: dict[str, str] = {}
                    if tot_raw > 0.0:
                        for tgt, wv in raw_w.items():
                            new_weights[tgt] = round(wv / tot_raw, 4)
                            new_reasons[tgt] = (
                                f"跨资产轮动目标 {new_weights[tgt] * 100:.1f}%："
                                + "；".join(slot_reasons.get(tgt, []))
                            )
                    for s_code in port_contexts:
                        if s_code not in new_reasons:
                            sc_txt = f"{scores[s_code]:+.2f}" if s_code in scores else "N/A"
                            new_reasons[s_code] = f"跨资产轮动调出(Score {sc_txt}) → 目标 0%"

                    rot_state["weights"] = new_weights
                    rot_state["reasons"] = new_reasons

        desired_weight = float(rot_state["weights"].get(sym, 0.0))
        score_now = rot_state["scores"].get(sym)
        if score_now is not None:
            snap["ROTATION_SCORE"] = round(float(score_now), 3)
        snap["TARGET_WEIGHT_PCT"] = round(desired_weight * 100.0, 1)
        ctx.record_indicator_snapshot(bar.timestamp, snap)

        prev_w = float(rot_state["emitted_weights"].get(sym, 0.0))
        if abs(desired_weight - prev_w) < 1e-4:
            return []

        rot_state["emitted_weights"][sym] = desired_weight
        side = SignalSide.BUY if desired_weight > prev_w else SignalSide.SELL
        reason = rot_state["reasons"].get(
            sym,
            f"跨资产轮动：目标仓位 {prev_w * 100:.1f}% → {desired_weight * 100:.1f}%",
        )
        ind_payload: dict[str, float | str] = {"target_weight": desired_weight}
        if r2_slope is not None:
            ind_payload["r2_slope"] = round(r2_slope, 4)
        if score_now is not None:
            ind_payload["rotation_score"] = round(float(score_now), 3)
        if prem_z is not None:
            ind_payload["prem_z60"] = round(prem_z, 2)

        return [
            self.make_signal(
                bar,
                side,
                reason=reason,
                indicators=ind_payload,
                strength=max(0.1, abs(desired_weight - prev_w)),
                target_weight=desired_weight,
            )
        ]
