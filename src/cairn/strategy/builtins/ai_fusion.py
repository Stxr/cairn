"""Provider-agnostic AI Volume-Price + Longbridge News Fusion Strategy.

Two-stage hybrid architecture:
1. Fast local quantitative gate computes VWAP / EMA / RVOL / CMF / MFI on every bar and
   identifies high-value volume-price inflection bars (respecting cooldown & call budget).
2. Injects point-in-time Longbridge news (strictly `published_at <= bar.timestamp`, zero
   look-ahead) and recent K-line structure into the injected `AiEvaluator` (backed by any
   configured `LLMProvider`, e.g. Google Gemini today or OpenAI/Anthropic/local LLM later).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, ClassVar

from cairn.core.models import Bar, Signal, SignalSide
from cairn.data.storage import MARKET_TIMEZONES
from cairn.strategy.base import (
    AiDecision,
    AiEvaluator,
    BaseStrategy,
    StrategyContext,
    StrategyParamSpec,
    calc_cmf,
    calc_ema_series,
    calc_mfi,
    calc_rvol,
)


def _filter_point_in_time_news(
    news_items: list[dict[str, Any]],
    bar_ts: datetime,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Return up to `limit` latest news items published strictly at or before `bar_ts`."""
    if not news_items:
        return []
    eligible: list[tuple[datetime, dict[str, Any]]] = []
    for item in news_items:
        raw_ts = item.get("published_at")
        if not raw_ts:
            continue
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt <= bar_ts:
                eligible.append((dt, item))
        except ValueError:
            continue
    eligible.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in eligible[:limit]]


class AiFusionStrategy(BaseStrategy):
    DISPLAY_NAME: ClassVar[str] = "AI 量价资讯融合"
    DESCRIPTION: ClassVar[str] = (
        "两阶段 AI 混合策略：本地量价引擎实时监测放量异动与资金流拐点（VWAP/RVOL/CMF/MFI），"
        "在关键节点调用可插拔 AI 模型（当前默认 Gemini）结合持仓与当时点之前的长桥资讯（零未来函数）给出买卖决策。"
    )
    CATEGORY: ClassVar[str] = "ai"
    SUPPORTS_GRID: ClassVar[bool] = False
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = [
        StrategyParamSpec("trigger_rvol", "异动触发量比", "float", 1.5, 0.8, 5.0, 0.1, "触发 AI 研判的量比阈值"),
        StrategyParamSpec("min_confidence", "最小 AI 置信度", "float", 0.65, 0.3, 0.95, 0.05, "仅执行置信度高于该阈值的 AI 买卖信号"),
        StrategyParamSpec("cooldown_bars", "研判冷却 K 线数", "int", 25, 3, 240, 1, "两次 AI 调用之间最少间隔 K 线数"),
        StrategyParamSpec("max_ai_calls", "单次最大调用数", "int", 12, 1, 40, 1, "保护 API 延迟与额度的单次回测最大 AI 调用次数"),
        StrategyParamSpec("mfi_period", "MFI 资金流周期", "int", 14, 5, 40, 1, "辅助触发与上下文展示的 MFI 窗口"),
    ]

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        conf = float(params.get("min_confidence", 0.65))
        cooldown = int(params.get("cooldown_bars", 25))
        max_calls = int(params.get("max_ai_calls", 12))
        return 0.0 < conf <= 1.0 and cooldown >= 1 and 1 <= max_calls <= 60

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        trigger_rvol = float(self.params.get("trigger_rvol", 1.5))
        min_conf = float(self.params.get("min_confidence", 0.65))
        cooldown_bars = int(self.params.get("cooldown_bars", 25))
        max_ai_calls = int(self.params.get("max_ai_calls", 12))
        mfi_p = int(self.params.get("mfi_period", 14))

        bars = ctx.history(bar.symbol, 80)
        if len(bars) < max(mfi_p + 2, 22):
            return []

        closes = [b.close for b in bars]
        ema_fast = calc_ema_series(closes, 9)
        ema_slow = calc_ema_series(closes, 21)
        rvol = calc_rvol([b.volume for b in bars], 20)
        cmf = calc_cmf(bars, 20) or 0.0
        mfi = calc_mfi(bars, mfi_p) or 50.0

        # Compute session/rolling VWAP
        if bar.period.is_intraday:
            tz = MARKET_TIMEZONES[bar.market]
            day_key = bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")
            vwap_bars = [b for b in bars if b.timestamp.astimezone(tz).strftime("%Y-%m-%d") == day_key]
        else:
            vwap_bars = bars[-20:]
        cum_pv = sum(((b.high + b.low + b.close) / 3.0) * float(max(b.volume, 1)) for b in vwap_bars)
        cum_v = sum(float(max(b.volume, 1)) for b in vwap_bars)
        vwap = (cum_pv / cum_v) if cum_v > 0 else bar.close

        state_key = f"ai_fusion:{self.name}:{bar.symbol}"
        st = ctx.state.get(state_key)
        if st is None:
            st = {
                "bars_seen": 0,
                "last_ai_bar_idx": -999999,
                "calls_made": 0,
                "last_conf_pct": 0.0,
            }
            ctx.state[state_key] = st
        st["bars_seen"] += 1

        indicators_num: dict[str, float] = {
            "vwap": round(vwap, 4),
            "ema_9": round(ema_fast[-1], 4),
            "ema_21": round(ema_slow[-1], 4),
            f"mfi_{mfi_p}": round(mfi, 2),
            "cmf": round(cmf, 3),
            "rvol": round(rvol, 2),
        }

        # Stage 1: Quantitative inflection gate
        prev_diff = ema_fast[-2] - ema_slow[-2]
        curr_diff = ema_fast[-1] - ema_slow[-1]
        ema_crossed = (prev_diff <= 0 < curr_diff) or (prev_diff >= 0 > curr_diff)
        is_candidate = (
            rvol >= trigger_rvol
            or mfi <= 28.0
            or mfi >= 72.0
            or ema_crossed
            or abs(cmf) >= 0.22
        )

        evaluator: AiEvaluator | None = ctx.state.get("ai_evaluator")
        ai_stats: dict[str, Any] = ctx.state.setdefault(
            "ai_stats",
            {"calls": 0, "cache_hits": 0, "buy_votes": 0, "sell_votes": 0, "hold_votes": 0, "errors": 0},
        )

        emitted: list[Signal] = []
        qty = ctx.position_qty(bar.symbol)

        if (
            is_candidate
            and evaluator is not None
            and (st["bars_seen"] - st["last_ai_bar_idx"]) >= cooldown_bars
            and st["calls_made"] < max_ai_calls
        ):
            st["last_ai_bar_idx"] = st["bars_seen"]
            st["calls_made"] += 1
            news_pool: list[dict[str, Any]] = ctx.state.get("news_items") or []
            pit_news = _filter_point_in_time_news(news_pool, bar.timestamp, limit=6)

            try:
                decision: AiDecision = evaluator.evaluate_bar(
                    symbol=bar.symbol,
                    bar=bar,
                    recent_bars=bars[-15:],
                    indicators=indicators_num,
                    position_qty=qty,
                    news_headlines=pit_news,
                )
            except Exception:
                ai_stats["errors"] = int(ai_stats.get("errors", 0)) + 1
                decision = AiDecision(action="HOLD", confidence=0.0, sentiment=0.0, reason="AI 调用失败降级观望")

            ai_stats["calls"] = int(ai_stats.get("calls", 0)) + 1
            if decision.from_cache:
                ai_stats["cache_hits"] = int(ai_stats.get("cache_hits", 0)) + 1

            act = decision.action.upper().strip()
            if act == "BUY":
                ai_stats["buy_votes"] = int(ai_stats.get("buy_votes", 0)) + 1
            elif act == "SELL":
                ai_stats["sell_votes"] = int(ai_stats.get("sell_votes", 0)) + 1
            else:
                ai_stats["hold_votes"] = int(ai_stats.get("hold_votes", 0)) + 1

            st["last_conf_pct"] = round(decision.confidence * 100.0, 1)

            sig_indicators: dict[str, float | str] = {
                **indicators_num,
                "ai_conf": round(decision.confidence, 2),
                "ai_sent": round(decision.sentiment, 2),
                "pit_news": len(pit_news),
            }
            if decision.confidence >= min_conf:
                if act == "BUY" and qty == 0:
                    emitted.append(
                        self.make_signal(
                            bar,
                            SignalSide.BUY,
                            reason=f"[AI 置信 {decision.confidence * 100:.0f}%] {decision.reason}",
                            indicators=sig_indicators,
                            strength=decision.confidence,
                        )
                    )
                elif act == "SELL" and qty > 0:
                    emitted.append(
                        self.make_signal(
                            bar,
                            SignalSide.SELL,
                            reason=f"[AI 置信 {decision.confidence * 100:.0f}%] {decision.reason}",
                            indicators=sig_indicators,
                            strength=decision.confidence,
                        )
                    )

        ctx.record_indicator_snapshot(
            bar.timestamp,
            {
                "vwap": indicators_num["vwap"],
                "ema_9": indicators_num["ema_9"],
                "ema_21": indicators_num["ema_21"],
                f"mfi_{mfi_p}": indicators_num[f"mfi_{mfi_p}"],
                "ai_conf_pct": st["last_conf_pct"],
            },
        )
        return emitted
