"""Pluggable LLM Provider abstraction and provider-agnostic AI Service.

Architecture:
- `LLMProvider` (ABC): minimal contract for any JSON-capable LLM backend (Gemini, OpenAI,
  Anthropic, DeepSeek, Ollama, etc.). Only implements transport & auth; zero quant/prompt logic.
- `GeminiProvider`: default adapter calling Google Gemini REST API via `httpx`.
- `AiService`: provider-agnostic domain service owning volume-price feature summarization,
  prompts, response normalization, and decision caching — decoupled from any specific vendor.
"""

from __future__ import annotations

import json
import os
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

import httpx

from cairn.core.config import CairnSettings
from cairn.core.models import Bar
from cairn.service.auth_service import AuthService
from cairn.strategy.base import (
    AiDecision,
    calc_atr,
    calc_cmf,
    calc_ema_series,
    calc_mfi,
    calc_obv_series,
    calc_rsi,
    calc_rvol,
)

# ---------------------------------------------------------------------------
# 1. Minimal Pluggable LLM Provider Abstraction
# ---------------------------------------------------------------------------


class LLMProvider(ABC):
    """Minimal vendor-neutral interface for structured JSON completions."""

    provider_id: str = "custom"
    display_name: str = "Custom LLM"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if credentials/config are ready for live calls."""

    @abstractmethod
    def resolve_model(self, override: str | None = None) -> str:
        """Return the effective model identifier."""

    def resolve_thinking_level(self, override: str | None = None) -> str:
        """Return the effective reasoning/thinking level (`low` | `medium` | `high` | `off`)."""
        norm = (override or "medium").strip().lower()
        if norm == "med":
            norm = "medium"
        return norm if norm in ("low", "medium", "high", "off") else "medium"

    @abstractmethod
    def available_models(self) -> list[str]:
        """Return suggested model identifiers for UI selection."""

    def available_thinking_levels(self) -> list[str]:
        return ["low", "medium", "high", "off"]

    @abstractmethod
    def missing_config_hint(self) -> str:
        """Human-readable hint shown when `is_configured()` is False."""

    @abstractmethod
    def complete_json_sync(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> str:
        """Synchronously request a JSON string completion from the provider."""

    @abstractmethod
    async def complete_json_async(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.25,
        max_tokens: int = 1200,
    ) -> str:
        """Asynchronously request a JSON string completion from the provider."""


# ---------------------------------------------------------------------------
# 2. Google Gemini Adapter (Default Provider)
# ---------------------------------------------------------------------------

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DEFAULT_MODEL = "gemini-4-neon"
GEMINI_SUGGESTED_MODELS = [
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-flash-latest",
    "gemini-pro-latest",
]
REGISTERED_AI_PROVIDERS = ["gemini"]


class GeminiProvider(LLMProvider):
    """Google Gemini REST API adapter using Cairn's existing `httpx` client."""

    provider_id: str = "gemini"
    display_name: str = "Google Gemini"

    def __init__(
        self,
        *,
        settings_getter: Any,
        timeout_seconds: float = 45.0,
    ) -> None:
        self._settings_getter = settings_getter
        self.timeout_seconds = timeout_seconds

    def _settings(self) -> CairnSettings:
        return self._settings_getter()

    def _api_key(self) -> str:
        key = self._settings().gemini_api_key.strip()
        return key or os.environ.get("GEMINI_API_KEY", "").strip()

    def is_configured(self) -> bool:
        return bool(self._api_key())

    def resolve_model(self, override: str | None = None) -> str:
        if override and override.strip():
            return override.strip()
        m = self._settings().gemini_model.strip()
        return m or os.environ.get("GEMINI_MODEL", "").strip() or GEMINI_DEFAULT_MODEL

    def resolve_thinking_level(self, override: str | None = None) -> str:
        raw = override if (override is not None and override.strip()) else (
            self._settings().cairn_ai_thinking_level.strip()
            or os.environ.get("CAIRN_AI_THINKING_LEVEL", "").strip()
            or "medium"
        )
        norm = raw.strip().lower()
        if norm == "med":
            norm = "medium"
        return norm if norm in ("low", "medium", "high", "off") else "medium"

    def available_models(self) -> list[str]:
        cur = self.resolve_model()
        models = list(GEMINI_SUGGESTED_MODELS)
        if cur not in models:
            models.insert(0, cur)
        return models

    def missing_config_hint(self) -> str:
        return "未检测到 GEMINI_API_KEY，请在 ~/.cairn/.env 中配置后重试。"

    def _build_request(
        self,
        prompt: str,
        *,
        model: str | None,
        thinking_level: str | None,
        temperature: float,
        max_tokens: int,
        include_thinking: bool = True,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        api_key = self._api_key()
        if not api_key:
            raise RuntimeError(self.missing_config_hint())
        eff_model = self.resolve_model(model)
        eff_level = self.resolve_thinking_level(thinking_level)
        url = f"{GEMINI_API_BASE}/models/{eff_model}:generateContent"
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        }
        if include_thinking and eff_level in ("low", "medium", "high"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": eff_level.upper()}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        return url, {"key": api_key}, payload

    @staticmethod
    def _extract_text(data: dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        cand = candidates[0]
        parts = cand.get("content", {}).get("parts") or []
        # Skip internal thought parts emitted by reasoning-enabled models
        non_thought = [str(p.get("text", "")) for p in parts if not p.get("thought") and p.get("text")]
        if non_thought:
            return "\n".join(non_thought)
        fallback = "\n".join(str(p.get("text", "")) for p in parts if p.get("text"))
        if not fallback and cand.get("finishReason") == "MAX_TOKENS":
            raise RuntimeError("Gemini 输出因达到 maxOutputTokens 上限被截断，可调低思考档位或重试。")
        return fallback

    def complete_json_sync(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> str:
        url, params, payload = self._build_request(
            prompt,
            model=model,
            thinking_level=thinking_level,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(url, params=params, json=payload)
            # Graceful fallback if a specific Gemini model doesn't accept thinkingLevel
            if resp.status_code == 400 and "thinking" in resp.text.lower() and "thinkingConfig" in payload["generationConfig"]:
                _, _, fallback_payload = self._build_request(
                    prompt,
                    model=model,
                    thinking_level="off",
                    temperature=temperature,
                    max_tokens=max_tokens,
                    include_thinking=False,
                )
                resp = client.post(url, params=params, json=fallback_payload)
            if resp.status_code != 200:
                raise RuntimeError(f"Gemini API HTTP {resp.status_code}: {resp.text[:240]}")
            return self._extract_text(resp.json())

    async def complete_json_async(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.25,
        max_tokens: int = 3072,
    ) -> str:
        url, params, payload = self._build_request(
            prompt,
            model=model,
            thinking_level=thinking_level,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(url, params=params, json=payload)
            if resp.status_code == 400 and "thinking" in resp.text.lower() and "thinkingConfig" in payload["generationConfig"]:
                _, _, fallback_payload = self._build_request(
                    prompt,
                    model=model,
                    thinking_level="off",
                    temperature=temperature,
                    max_tokens=max_tokens,
                    include_thinking=False,
                )
                resp = await client.post(url, params=params, json=fallback_payload)
            if resp.status_code != 200:
                raise RuntimeError(f"Gemini API HTTP {resp.status_code}: {resp.text[:300]}")
            return self._extract_text(resp.json())


def build_llm_provider(auth_service: AuthService, provider_id: str | None = None) -> LLMProvider:
    """Factory resolving the active `LLMProvider` from config (extensible without touching callers)."""
    pid = (provider_id or auth_service.settings.cairn_ai_provider or "gemini").strip().lower()
    if pid == "gemini":
        return GeminiProvider(settings_getter=lambda: auth_service.settings)
    raise ValueError(f"Unsupported CAIRN_AI_PROVIDER '{pid}'. Currently registered: ['gemini']")


# ---------------------------------------------------------------------------
# 3. Provider-Agnostic AI Domain Service (Prompts, Volume-Price Summary, Cache)
# ---------------------------------------------------------------------------


def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse JSON from LLM output, tolerating fenced markdown blocks if present."""
    raw = text.strip()
    if not raw:
        raise ValueError("AI 模型返回为空")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        parsed = json.loads(m.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"无法解析 AI JSON 输出: {raw[:200]}")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def summarize_bars_volume_price(bars: list[Bar]) -> dict[str, Any]:
    """Compute a compact, deterministic volume-price technical snapshot from bars."""
    if not bars:
        return {"bars_count": 0}

    closes = [b.close for b in bars]
    vols = [b.volume for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    change_pct = ((last.close - prev.close) / prev.close * 100.0) if prev.close > 0 else 0.0

    win = bars[-30:]
    cum_pv = sum(((b.high + b.low + b.close) / 3.0) * float(max(b.volume, 1)) for b in win)
    cum_v = sum(float(max(b.volume, 1)) for b in win)
    vwap = (cum_pv / cum_v) if cum_v > 0 else last.close

    ema9 = calc_ema_series(closes, 9)[-1] if closes else last.close
    ema21 = calc_ema_series(closes, 21)[-1] if closes else last.close
    rsi14 = calc_rsi(closes, 14)
    mfi14 = calc_mfi(bars, 14)
    cmf20 = calc_cmf(bars, 20)
    rvol20 = calc_rvol(vols, 20)
    atr14 = calc_atr(bars, 14)
    obv = calc_obv_series(bars)
    obv_ema = calc_ema_series(obv, 20) if obv else []
    obv_trend = "up" if (obv and obv_ema and obv[-1] > obv_ema[-1]) else "down"

    recent_high = max(b.high for b in bars[-20:])
    recent_low = min(b.low for b in bars[-20:])

    return {
        "bars_count": len(bars),
        "latest_timestamp": last.timestamp.isoformat(),
        "latest_open": round(last.open, 4),
        "latest_high": round(last.high, 4),
        "latest_low": round(last.low, 4),
        "latest_close": round(last.close, 4),
        "latest_volume": int(last.volume),
        "bar_change_pct": round(change_pct, 2),
        "vwap_30": round(vwap, 4),
        "price_vs_vwap_pct": round(((last.close - vwap) / vwap * 100.0) if vwap > 0 else 0.0, 2),
        "ema_9": round(ema9, 4),
        "ema_21": round(ema21, 4),
        "ema_trend": "bullish" if ema9 > ema21 else "bearish",
        "rvol_20": round(rvol20, 2),
        "cmf_20": round(cmf20, 3) if cmf20 is not None else None,
        "mfi_14": round(mfi14, 2) if mfi14 is not None else None,
        "rsi_14": round(rsi14, 2) if rsi14 is not None else None,
        "atr_14": round(atr14, 4) if atr14 is not None else None,
        "obv_trend": obv_trend,
        "recent_20_high": round(recent_high, 4),
        "recent_20_low": round(recent_low, 4),
    }


class AiService:
    """Provider-agnostic AI orchestration for strategies (`AiEvaluator`) and research briefs."""

    def __init__(
        self,
        *,
        provider: LLMProvider,
        auth_service: AuthService | None = None,
    ) -> None:
        self.provider = provider
        self._auth_service = auth_service
        self._decision_cache: dict[tuple[str, str, int, str, str, str], AiDecision] = {}

    @classmethod
    def from_auth_service(cls, auth_service: AuthService) -> AiService:
        return cls(provider=build_llm_provider(auth_service), auth_service=auth_service)

    def get_status(self) -> dict[str, Any]:
        """Return safe AI readiness status without ever exposing secrets."""
        return {
            "provider": self.provider.provider_id,
            "provider_label": self.provider.display_name,
            "configured": self.provider.is_configured(),
            "model": self.provider.resolve_model(),
            "thinking_level": self.provider.resolve_thinking_level(),
            "available_models": self.provider.available_models(),
            "available_thinking_levels": self.provider.available_thinking_levels(),
            "available_providers": list(REGISTERED_AI_PROVIDERS),
        }

    def update_config(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        """Persist AI provider/model/thinking_level to `.env` via AuthService and hot-reload."""
        if self._auth_service is None:
            raise RuntimeError("当前 AiService 未绑定 AuthService，无法持久化配置。")
        self._auth_service.update_ai_config(
            provider=provider,
            model=model,
            thinking_level=thinking_level,
        )
        if provider is not None and provider.strip().lower() != self.provider.provider_id:
            self.provider = build_llm_provider(self._auth_service, provider_id=provider)
        return self.get_status()

    def _build_bar_prompt(
        self,
        *,
        symbol: str,
        bar: Bar,
        recent_bars: list[Bar],
        indicators: dict[str, float],
        position_qty: int,
        news_headlines: list[dict[str, Any]],
    ) -> str:
        compact_bars = [
            {
                "t": b.timestamp.strftime("%m-%d %H:%M"),
                "o": round(b.open, 3),
                "h": round(b.high, 3),
                "l": round(b.low, 3),
                "c": round(b.close, 3),
                "v": int(b.volume),
            }
            for b in recent_bars[-12:]
        ]
        compact_news = [
            {
                "time": str(n.get("published_at", ""))[:16],
                "title": str(n.get("title", ""))[:100],
            }
            for n in news_headlines[:5]
        ]
        pos_desc = "已持多仓(可考虑SELL止盈/止损或HOLD继续持有)" if position_qty > 0 else "当前空仓(可考虑BUY入场或HOLD观望)"
        return (
            "你是一名纪律严明的机构量化交易决策引擎，专精量价分析（VWAP、RVOL量比、CMF蔡金资金流、MFI资金流量、EMA结构）与事件资讯融合。\n"
            f"标的: {symbol} ({bar.market.value}, 周期 {bar.period.value})\n"
            f"当前状态: {pos_desc}\n"
            f"当前K线指标: {json.dumps(indicators, ensure_ascii=False)}\n"
            f"近12根K线(OHLCV): {json.dumps(compact_bars, ensure_ascii=False)}\n"
            f"当时点之前最新长桥资讯: {json.dumps(compact_news, ensure_ascii=False) if compact_news else '无最新资讯，仅依据量价结构判断'}\n\n"
            "请严格输出一个 JSON 对象，不要包含任何多余文字，字段如下：\n"
            '{"action": "BUY" | "SELL" | "HOLD", "confidence": 0.0到1.0之间的小数, '
            '"sentiment": -1.0到1.0之间的小数, "reason": "35字以内的中文核心量价与资讯判断理由"}\n'
            "规则：若空仓绝不返回 SELL（用 HOLD）；若持仓绝不返回 BUY（用 HOLD）；信号不明确时优先返回 HOLD。"
        )

    def evaluate_bar(
        self,
        *,
        symbol: str,
        bar: Bar,
        recent_bars: list[Bar],
        indicators: dict[str, float],
        position_qty: int,
        news_headlines: list[dict[str, Any]],
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> AiDecision:
        """Synchronous `AiEvaluator` implementation used inside BacktestEngine & Live strategies."""
        if not self.provider.is_configured():
            raise RuntimeError(self.provider.missing_config_hint())

        eff_model = self.provider.resolve_model(model)
        eff_thinking = self.provider.resolve_thinking_level(thinking_level)
        pos_bucket = 1 if position_qty > 0 else 0
        cache_key = (
            self.provider.provider_id,
            symbol.upper(),
            pos_bucket,
            bar.timestamp.isoformat(),
            eff_model,
            eff_thinking,
        )
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            return AiDecision(
                action=cached.action,
                confidence=cached.confidence,
                sentiment=cached.sentiment,
                reason=cached.reason,
                from_cache=True,
            )

        prompt = self._build_bar_prompt(
            symbol=symbol,
            bar=bar,
            recent_bars=recent_bars,
            indicators=indicators,
            position_qty=position_qty,
            news_headlines=news_headlines,
        )
        text = self.provider.complete_json_sync(
            prompt,
            model=eff_model,
            thinking_level=eff_thinking,
            temperature=0.15,
            max_tokens=4096,
        )
        obj = _extract_json_object(text)
        action = str(obj.get("action", "HOLD")).upper().strip()
        if action not in ("BUY", "SELL", "HOLD"):
            action = "HOLD"
        confidence = _clamp(float(obj.get("confidence", 0.5) or 0.0), 0.0, 1.0)
        sentiment = _clamp(float(obj.get("sentiment", 0.0) or 0.0), -1.0, 1.0)
        reason = str(obj.get("reason", "") or "量价综合研判").strip()[:120]

        decision = AiDecision(
            action=action,
            confidence=confidence,
            sentiment=sentiment,
            reason=reason,
            from_cache=False,
        )
        if len(self._decision_cache) > 4000:
            self._decision_cache.clear()
        self._decision_cache[cache_key] = decision
        return decision

    async def analyze_symbol_intel(
        self,
        *,
        symbol: str,
        period: str,
        bars: list[Bar],
        news: list[dict[str, Any]],
        topics: list[dict[str, Any]],
        market_temperatures: dict[str, dict[str, Any]],
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        """Generate a structured institutional volume-price + Longbridge news brief."""
        if not self.provider.is_configured():
            raise RuntimeError(self.provider.missing_config_hint())

        eff_model = self.provider.resolve_model(model)
        eff_thinking = self.provider.resolve_thinking_level(thinking_level)
        vp_snapshot = summarize_bars_volume_price(bars)
        recent_bars = [
            {
                "t": b.timestamp.strftime("%Y-%m-%d %H:%M"),
                "o": round(b.open, 3),
                "h": round(b.high, 3),
                "l": round(b.low, 3),
                "c": round(b.close, 3),
                "v": int(b.volume),
            }
            for b in bars[-20:]
        ]
        compact_news = [
            {
                "time": str(n.get("published_at", ""))[:16],
                "title": str(n.get("title", ""))[:120],
                "desc": str(n.get("description", ""))[:160],
                "likes": n.get("likes_count", 0),
                "comments": n.get("comments_count", 0),
            }
            for n in news[:12]
        ]
        compact_topics = [
            {
                "time": str(t.get("published_at", ""))[:16],
                "title": str(t.get("title", ""))[:100],
                "likes": t.get("likes_count", 0),
            }
            for t in topics[:6]
        ]

        prompt = (
            "你是 Cairn 叠石量化的首席 AI 量价与资讯投研分析师。请综合以下「量价技术数据 + 长桥实时资讯 + 社区讨论 + 市场温度」，"
            "输出一份专业、客观、可落地的中文量化研判 JSON（严禁输出免责套话或 Markdown 代码块，仅输出合法 JSON）。\n\n"
            f"标的: {symbol} | K线周期: {period}\n"
            f"量价指标快照: {json.dumps(vp_snapshot, ensure_ascii=False)}\n"
            f"最近20根K线: {json.dumps(recent_bars, ensure_ascii=False)}\n"
            f"长桥最新个股资讯({len(compact_news)}条): {json.dumps(compact_news, ensure_ascii=False)}\n"
            f"长桥社区讨论({len(compact_topics)}条): {json.dumps(compact_topics, ensure_ascii=False)}\n"
            f"三地市场温度: {json.dumps(market_temperatures, ensure_ascii=False)}\n\n"
            "请严格按以下 JSON 结构返回：\n"
            "{\n"
            '  "verdict": "BULLISH" | "CAUTIOUSLY_BULLISH" | "NEUTRAL" | "CAUTIOUSLY_BEARISH" | "BEARISH",\n'
            '  "verdict_label": "看多" | "谨慎看多" | "中性观望" | "谨慎看空" | "看空",\n'
            '  "confidence": 0.0到1.0,\n'
            '  "sentiment_score": -1.0到1.0（负偏空、正偏多）,\n'
            '  "headline": "一句话核心研判结论（30字以内）",\n'
            '  "volume_price_diagnosis": "120字以内，结合 VWAP、RVOL、CMF、MFI、OBV 与价格结构分析当前量价配合状态（如放量突破、缩量回调、量价背离、低位吸筹等）",\n'
            '  "news_catalysts": [\n'
            '    {"impact": "POSITIVE" | "NEGATIVE" | "NEUTRAL", "point": "提炼的关键资讯/社区催化要点"}\n'
            "  ],\n"
            '  "key_levels": {"support": 支撑价数字或null, "resistance": 阻力价数字或null},\n'
            '  "risks": ["核心风险点1", "核心风险点2"],\n'
            '  "recommended_strategy": {\n'
            '    "type": "vwap_reversion" | "vpa_breakout" | "mfi_flow" | "ema_cross" | "orb_breakout" | "rsi_reversion",\n'
            '    "reason": "为何当前行情结构最适合该策略（40字以内）"\n'
            "  }\n"
            "}\n"
        )

        text = await self.provider.complete_json_async(
            prompt,
            model=eff_model,
            thinking_level=eff_thinking,
            temperature=0.25,
            max_tokens=8192,
        )
        obj = _extract_json_object(text)

        rec = obj.get("recommended_strategy") or {}
        rec_type = str(rec.get("type", "vwap_reversion")).strip().lower()
        if rec_type not in (
            "vwap_reversion",
            "vpa_breakout",
            "mfi_flow",
            "ema_cross",
            "orb_breakout",
            "rsi_reversion",
        ):
            rec_type = "vwap_reversion"

        return {
            "symbol": symbol.upper(),
            "period": period,
            "provider": self.provider.provider_id,
            "provider_label": self.provider.display_name,
            "model": eff_model,
            "thinking_level": eff_thinking,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "verdict": str(obj.get("verdict", "NEUTRAL")).upper(),
            "verdict_label": str(obj.get("verdict_label", "中性观望")),
            "confidence": round(_clamp(float(obj.get("confidence", 0.5) or 0.5), 0.0, 1.0), 2),
            "sentiment_score": round(_clamp(float(obj.get("sentiment_score", 0.0) or 0.0), -1.0, 1.0), 2),
            "headline": str(obj.get("headline", "量价与资讯综合研判完成")),
            "volume_price_diagnosis": str(obj.get("volume_price_diagnosis", "")),
            "news_catalysts": list(obj.get("news_catalysts") or [])[:6],
            "key_levels": obj.get("key_levels") or {"support": None, "resistance": None},
            "risks": [str(r) for r in (obj.get("risks") or [])[:5]],
            "recommended_strategy": {
                "type": rec_type,
                "reason": str(rec.get("reason", "")),
            },
            "volume_price_snapshot": vp_snapshot,
            "news_used": len(compact_news),
            "topics_used": len(compact_topics),
        }
