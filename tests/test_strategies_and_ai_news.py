"""Offline unit tests for volume-price strategies, pluggable LLMProvider/AiService, and News/AI web APIs."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.grid import run_parameter_grid
from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.service.ai_service import AiService, LLMProvider, summarize_bars_volume_price
from cairn.strategy import STRATEGY_REGISTRY, create_strategy, list_strategy_metadata
from cairn.strategy.base import calc_atr, calc_cmf, calc_mfi, calc_obv_series, calc_rvol
from cairn.web.app import create_app


def _make_volume_price_bars(symbol: str = "700.HK", count: int = 180) -> list[Bar]:
    """Generate realistic volume-price bars with surges, dips, breakouts, and pullbacks."""
    market = Market.from_symbol(symbol)
    start = datetime(2026, 3, 2, 1, 30, tzinfo=timezone.utc)
    bars: list[Bar] = []
    for i in range(count):
        ts = start + timedelta(minutes=i)
        wave = 14.0 * math.sin(i / 10.0) + 0.08 * i
        base = 400.0 + wave
        slope = math.cos(i / 10.0)
        # Strong volume spikes on troughs & breakouts
        is_spike = (i % 15 == 0) or abs(slope) > 0.85
        vol = 38_000 if is_spike else 10_000 + (i % 5) * 1_500
        if slope >= 0:
            open_p = base - 0.6
            close_p = base + 0.9
            high_p = close_p + 0.4
            low_p = open_p - 0.7
        else:
            open_p = base + 0.6
            close_p = base - 0.7
            high_p = open_p + 0.4
            low_p = close_p - 0.9
        # Give bottom troughs bullish rejection candles for VWAP/MFI
        if math.sin(i / 10.0) < -0.82:
            low_p = base - 3.0
            open_p = base - 1.2
            close_p = base - 0.3
            high_p = base + 0.3
            vol = 45_000
        bars.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.MIN_1,
                timestamp=ts,
                open=round(open_p, 3),
                high=round(high_p, 3),
                low=round(low_p, 3),
                close=round(close_p, 3),
                volume=vol,
                raw_volume=vol,
                turnover=round(base * vol, 2),
            )
        )
    return bars


class _FakeLLMProvider(LLMProvider):
    """Test double proving AiService & AiFusionStrategy are 100% decoupled from Gemini."""

    provider_id = "fake_llm"
    display_name = "Fake Test LLM"

    def __init__(self, *, configured: bool = True) -> None:
        self._configured = configured
        self.sync_prompts: list[str] = []
        self.async_prompts: list[str] = []
        self._toggle = 0

    def is_configured(self) -> bool:
        return self._configured

    def resolve_model(self, override: str | None = None) -> str:
        return (override or "").strip() or "fake-model-v1"

    def available_models(self) -> list[str]:
        return ["fake-model-v1", "fake-model-pro"]

    def missing_config_hint(self) -> str:
        return "Fake LLM 未配置"

    def complete_json_sync(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> str:
        self.sync_prompts.append(prompt)
        self._toggle += 1
        if "当前空仓" in prompt:
            return json.dumps(
                {
                    "action": "BUY",
                    "confidence": 0.82,
                    "sentiment": 0.45,
                    "reason": "放量突破且资金流向好",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "action": "SELL",
                "confidence": 0.78,
                "sentiment": -0.25,
                "reason": "高位放量滞涨止盈",
            },
            ensure_ascii=False,
        )

    async def complete_json_async(
        self,
        prompt: str,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.25,
        max_tokens: int = 1200,
    ) -> str:
        self.async_prompts.append(prompt)
        return json.dumps(
            {
                "verdict": "CAUTIOUSLY_BULLISH",
                "verdict_label": "谨慎看多",
                "confidence": 0.76,
                "sentiment_score": 0.38,
                "headline": "量价温和放大，短线偏多",
                "volume_price_diagnosis": "价格站上 VWAP 且 CMF 资金流为正，量比配合健康。",
                "news_catalysts": [
                    {"impact": "POSITIVE", "point": "业绩超预期带动买盘"},
                ],
                "key_levels": {"support": 395.0, "resistance": 420.0},
                "risks": ["短线乖离扩大"],
                "recommended_strategy": {
                    "type": "vpa_breakout",
                    "reason": "当前呈现量价齐升结构，适合 VPA 动能突破策略",
                },
            },
            ensure_ascii=False,
        )


def test_volume_price_indicators_and_registry() -> None:
    bars = _make_volume_price_bars("AAPL.US", count=80)
    obv = calc_obv_series(bars)
    cmf = calc_cmf(bars, 20)
    mfi = calc_mfi(bars, 14)
    atr = calc_atr(bars, 14)
    rvol = calc_rvol([b.volume for b in bars], 20)

    assert len(obv) == len(bars)
    assert cmf is not None and -1.0 <= cmf <= 1.0
    assert mfi is not None and 0.0 <= mfi <= 100.0
    assert atr is not None and atr > 0
    assert rvol > 0

    meta = {m["type"]: m for m in list_strategy_metadata()}
    assert {"vwap_reversion", "vpa_breakout", "mfi_flow", "ai_fusion"}.issubset(meta)
    assert meta["vwap_reversion"]["category"] == "volume_price"
    assert meta["vpa_breakout"]["category"] == "volume_price"
    assert meta["mfi_flow"]["category"] == "volume_price"
    assert meta["ai_fusion"]["category"] == "ai"
    assert meta["ai_fusion"]["supports_grid"] is False


def test_new_volume_price_strategies_backtest_and_grid() -> None:
    bars = _make_volume_price_bars("AAPL.US", count=180)
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=2.0)

    # 1. VWAP Reversion
    s_vwap = create_strategy(
        "vwap_reversion", params={"band_std": 1.2, "exit_std": 0.2, "min_rvol": 1.0, "min_bars": 8}
    )
    r_vwap = engine.run("AAPL.US", Period.MIN_1, bars, s_vwap, record_indicators=True)
    assert "vwap" in r_vwap.indicator_series
    assert r_vwap.indicator_panes["vwap"] == "main"
    assert r_vwap.indicator_panes["rvol"] == "sub"
    assert r_vwap.total_trades >= 1

    # 2. VPA Breakout
    s_vpa = create_strategy(
        "vpa_breakout",
        params={"breakout_period": 12, "exit_period": 6, "cmf_period": 12, "min_cmf": 0.0, "min_rvol": 1.0},
    )
    r_vpa = engine.run("AAPL.US", Period.MIN_1, bars, s_vpa, record_indicators=True)
    assert "dc_high" in r_vpa.indicator_series
    assert r_vpa.indicator_panes["dc_high"] == "main"
    assert r_vpa.indicator_panes["cmf"] == "sub"
    assert r_vpa.total_trades >= 1

    # 3. MFI Flow
    s_mfi = create_strategy(
        "mfi_flow", params={"mfi_period": 10, "oversold": 35.0, "overbought": 65.0, "trend_ema": 20, "min_rvol": 0.8}
    )
    r_mfi = engine.run("AAPL.US", Period.MIN_1, bars, s_mfi, record_indicators=True)
    assert "mfi_10" in r_mfi.indicator_series
    assert r_mfi.indicator_panes["mfi_10"] == "sub"
    assert r_mfi.indicator_panes["ema_20"] == "main"
    assert r_mfi.total_trades >= 1

    # 4. Grid Search works for volume-price strategies and blocks AI strategy
    grid = run_parameter_grid(
        symbol="AAPL.US",
        period=Period.MIN_1,
        bars=bars,
        strategy_type="vpa_breakout",
        x_param="breakout_period",
        x_values=[10, 15],
        y_param="exit_period",
        y_values=[5, 15],
    )
    assert grid.evaluated_combinations == 2  # (10,5), (15,5); (10,15) & (15,15) invalid
    assert grid.skipped_combinations == 2

    with pytest.raises(ValueError, match="不支持"):
        run_parameter_grid(
            symbol="AAPL.US",
            period=Period.MIN_1,
            bars=bars,
            strategy_type="ai_fusion",
            x_param="trigger_rvol",
            x_values=[1.2, 1.5],
        )


def test_ai_fusion_point_in_time_news_and_provider_abstraction() -> None:
    bars = _make_volume_price_bars("AAPL.US", count=150)
    provider = _FakeLLMProvider()
    ai_svc = AiService(provider=provider)

    past_news = {
        "id": "n-past",
        "title": "历史利好公告_PAST_VISIBLE",
        "published_at": (bars[0].timestamp - timedelta(hours=1)).isoformat(),
    }
    future_news = {
        "id": "n-future",
        "title": "未来剧透公告_FUTURE_MUST_NOT_LEAK",
        "published_at": (bars[-1].timestamp + timedelta(hours=2)).isoformat(),
    }

    ai_stats: dict[str, Any] = {"calls": 0, "cache_hits": 0, "buy_votes": 0, "sell_votes": 0, "hold_votes": 0, "errors": 0}
    engine = BacktestEngine(initial_capital=100_000.0)
    strat = create_strategy(
        "ai_fusion",
        params={"trigger_rvol": 1.2, "min_confidence": 0.65, "cooldown_bars": 15, "max_ai_calls": 4},
    )
    res = engine.run(
        "AAPL.US",
        Period.MIN_1,
        bars,
        strat,
        record_indicators=True,
        initial_state={
            "ai_evaluator": ai_svc,
            "news_items": [past_news, future_news],
            "ai_stats": ai_stats,
        },
    )

    assert 1 <= ai_stats["calls"] <= 4
    assert res.total_trades >= 1
    assert "vwap" in res.indicator_series
    assert "ai_conf_pct" in res.indicator_series
    # Verify zero look-ahead bias: future news never appears in any prompt
    assert provider.sync_prompts
    for p in provider.sync_prompts:
        assert "历史利好公告_PAST_VISIBLE" in p
        assert "未来剧透公告_FUTURE_MUST_NOT_LEAK" not in p

    # Re-running the same bars hits AiService decision cache (zero extra provider calls!)
    prev_prompt_count = len(provider.sync_prompts)
    ai_stats2: dict[str, Any] = {"calls": 0, "cache_hits": 0, "buy_votes": 0, "sell_votes": 0, "hold_votes": 0, "errors": 0}
    engine.run(
        "AAPL.US",
        Period.MIN_1,
        bars,
        create_strategy("ai_fusion", params={"trigger_rvol": 1.2, "min_confidence": 0.65, "cooldown_bars": 15, "max_ai_calls": 4}),
        initial_state={"ai_evaluator": ai_svc, "news_items": [past_news], "ai_stats": ai_stats2},
    )
    assert len(provider.sync_prompts) == prev_prompt_count
    assert ai_stats2["cache_hits"] == ai_stats2["calls"]


def test_web_api_news_and_ai_endpoints_never_leak_key(tmp_path: Path) -> None:
    secret_key = "AIzaSy_SUPER_SECRET_NEVER_LEAK_12345"
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        GEMINI_API_KEY=secret_key,
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    bars = _make_volume_price_bars("700.HK", count=140)
    store.save_bars(bars)

    class _FakeNewsService:
        def reset_clients(self) -> None:
            pass

        async def get_news(self, symbol: str, *, limit: int = 30, force_refresh: bool = False):
            return [
                {
                    "id": "101",
                    "kind": "news",
                    "title": f"{symbol} 财报超预期",
                    "description": "游戏与云业务稳健增长",
                    "url": "https://longbridge.com/news/101",
                    "published_at": (bars[0].timestamp - timedelta(hours=2)).isoformat(),
                    "comments_count": 12,
                    "likes_count": 45,
                    "shares_count": 8,
                }
            ]

        async def get_symbol_intel(self, symbol: str, **kwargs: Any):
            news = await self.get_news(symbol)
            return {
                "symbol": symbol,
                "market": Market.from_symbol(symbol).value,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "news_count": len(news),
                "topics_count": 1,
                "news": news,
                "topics": [
                    {
                        "id": "201",
                        "kind": "topic",
                        "title": "腾讯量价走势讨论",
                        "description": "资金持续流入",
                        "url": "https://longbridge.com/topics/201",
                        "published_at": bars[0].timestamp.isoformat(),
                        "comments_count": 5,
                        "likes_count": 20,
                        "shares_count": 2,
                    }
                ],
                "market_temperatures": {
                    "HK": {
                        "market": "HK",
                        "temperature": 58,
                        "valuation": 38,
                        "sentiment": 75,
                        "description": "适中偏暖",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                },
            }

    fake_provider = _FakeLLMProvider()
    fake_ai = AiService(provider=fake_provider)

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
        news_service=_FakeNewsService(),  # type: ignore[arg-type]
        ai_service=fake_ai,
    )
    client = TestClient(app)

    # 1. /api/ai/status & /api/strategies never leak secret
    r_ai = client.get("/api/ai/status")
    assert r_ai.status_code == 200
    assert secret_key not in r_ai.text
    assert r_ai.json()["provider"] == "fake_llm"
    assert r_ai.json()["configured"] is True

    r_strat = client.get("/api/strategies")
    assert r_strat.status_code == 200
    assert secret_key not in r_strat.text
    assert r_strat.json()["ai_status"]["configured"] is True

    # 2. /api/news returns news, topics & market temperature
    r_news = client.get("/api/news", params={"symbol": "700.HK"})
    assert r_news.status_code == 200
    nd = r_news.json()
    assert nd["news_count"] == 1
    assert nd["topics_count"] == 1
    assert nd["market_temperatures"]["HK"]["temperature"] == 58

    # 3. /api/ai/analyze returns structured volume-price + news brief
    r_an = client.post("/api/ai/analyze", json={"symbol": "700.HK", "period": "1m", "days": 7, "auto_sync": False})
    assert r_an.status_code == 200
    ad = r_an.json()
    assert ad["verdict"] == "CAUTIOUSLY_BULLISH"
    assert ad["provider"] == "fake_llm"
    assert ad["recommended_strategy"]["type"] == "vpa_breakout"
    assert ad["volume_price_snapshot"]["bars_count"] == 140
    assert secret_key not in r_an.text

    # 4. /api/backtest/run with ai_fusion returns ai_stats
    r_bt = client.post(
        "/api/backtest/run",
        json={
            "symbol": "700.HK",
            "period": "1m",
            "strategy_type": "ai_fusion",
            "params": {"trigger_rvol": 1.2, "cooldown_bars": 20, "max_ai_calls": 3},
            "auto_sync": False,
        },
    )
    assert r_bt.status_code == 200
    btd = r_bt.json()
    assert btd["ai_stats"]["calls"] >= 1
    assert btd["ai_stats"]["news_loaded"] == 1
    assert btd["ai_stats"]["provider"] == "fake_llm"

    # 5. /api/backtest/batch rejects ai_fusion cleanly
    r_batch = client.post(
        "/api/backtest/batch",
        json={"symbols": ["700.HK"], "period": "1m", "strategy_type": "ai_fusion"},
    )
    assert r_batch.status_code == 400
    assert summarize_bars_volume_price(bars)["bars_count"] == 140


async def test_three_adapter_ai_model_config_web_cli_feishu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify default gemini-4-neon (medium) and unified config persistence across Web, CLI, and Feishu Card 2.0."""
    from typer.testing import CliRunner

    from cairn.cli.main import app as cli_app
    from cairn.notify.cards import build_ai_config_card
    from cairn.notify.lark_bot import LarkCommandRouter
    from cairn.service.auth_service import AuthService

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("CAIRN_AI_THINKING_LEVEL", raising=False)

    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        GEMINI_API_KEY="AIza_fake_key_for_test",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    auth_svc = AuthService(settings=settings, state_db=state_db, store=store, env_path=tmp_path / ".env")
    ai_svc = AiService.from_auth_service(auth_svc)

    # 1. Default model is gemini-4-neon with medium thinking
    st0 = ai_svc.get_status()
    assert st0["provider"] == "gemini"
    assert st0["model"] == "gemini-4-neon"
    assert st0["thinking_level"] == "medium"

    # 2. Web API POST /api/ai/config persists to .env and hot-reloads
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        env_path=tmp_path / ".env",
        auth_service=auth_svc,
        ai_service=ai_svc,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)
    r_upd = client.post("/api/ai/config", json={"model": "gemini-4-argon", "thinking_level": "high"})
    assert r_upd.status_code == 200
    assert r_upd.json()["model"] == "gemini-4-argon"
    assert r_upd.json()["thinking_level"] == "high"
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "GEMINI_MODEL=gemini-4-argon" in env_text
    assert "CAIRN_AI_THINKING_LEVEL=high" in env_text

    # Invalid thinking level rejected cleanly
    r_bad = client.post("/api/ai/config", json={"thinking_level": "ultra_invalid"})
    assert r_bad.status_code == 400

    # 3. Feishu Card 2.0 /ai command & interactive callback buttons update the exact same .env
    router = LarkCommandRouter(
        state_db=state_db,
        store=store,
        quota_budget=380,
        ai_status_provider=ai_svc.get_status,
        ai_config_updater=ai_svc.update_config,
    )
    ai_card = await router.handle_text_command("/ai", sender_open_id="ou_owner")
    assert ai_card is not None and ai_card["schema"] == "2.0"
    assert "gemini-4-argon" in str(ai_card)

    toast_t, toast_m, updated_card = await router.handle_card_action(
        {"action": "set_ai_config", "model": "gemini-4-neon", "thinking_level": "medium"},
        operator_open_id="ou_owner",
    )
    assert toast_t == "success"
    assert "gemini-4-neon" in toast_m and "medium" in toast_m
    assert updated_card is not None and updated_card["schema"] == "2.0"
    assert ai_svc.get_status()["model"] == "gemini-4-neon"
    assert ai_svc.get_status()["thinking_level"] == "medium"

    # Text command shortcut `/ai gemini-3.8-flash low`
    cmd_card = await router.handle_text_command("/ai gemini-3.8-flash low", sender_open_id="ou_owner")
    assert cmd_card is not None and "gemini-3.8-flash" in str(cmd_card)
    assert ai_svc.get_status()["thinking_level"] == "low"

    # /status card shows current AI model and open_ai_config shortcut
    status_card = await router.handle_text_command("/status", sender_open_id="ou_owner")
    assert status_card is not None and "gemini-3.8-flash (low)" in str(status_card)
    ot, _, opened_card = await router.handle_card_action({"action": "open_ai_config"}, operator_open_id="ou_owner")
    assert ot == "info" and opened_card is not None and opened_card["schema"] == "2.0"
    assert build_ai_config_card(ai_svc.get_status())["schema"] == "2.0"

    # 4. CLI `cairn ai config` & `cairn ai status` update and read the same ~/.cairn/.env
    runner = CliRunner()
    res_cfg = runner.invoke(cli_app, ["ai", "config", "--model", "gemini-4-neon", "--thinking", "med"])
    assert res_cfg.exit_code == 0, res_cfg.output
    assert "gemini-4-neon" in res_cfg.output
    assert "medium" in res_cfg.output

    res_st = runner.invoke(cli_app, ["ai", "status"])
    assert res_st.exit_code == 0, res_st.output
    assert "gemini-4-neon" in res_st.output
    assert "medium" in res_st.output
    assert "AIza_fake_key_for_test" not in res_st.output


def test_news_service_content_url_normalization() -> None:
    from types import SimpleNamespace

    from cairn.service.news_service import _serialize_content_item

    # Absolute URL kept as-is
    n1 = _serialize_content_item(
        SimpleNamespace(id="307057494", title="Title", description="", url="https://longbridge.com/news/307057494"),
        "news",
    )
    assert n1["url"] == "https://longbridge.com/news/307057494"

    # Relative path & protocol-relative URLs normalized to https
    n2 = _serialize_content_item(
        SimpleNamespace(id="123", title="Rel", description="", url="/news/123"),
        "news",
    )
    assert n2["url"] == "https://longbridge.com/news/123"

    n3 = _serialize_content_item(
        SimpleNamespace(id="124", title="Proto", description="", url="//longbridge.com/topics/124"),
        "topic",
    )
    assert n3["url"] == "https://longbridge.com/topics/124"

    # Missing URL falls back to canonical Longbridge URL using id
    n4 = _serialize_content_item(
        SimpleNamespace(id="45427949", title="", description="讨论内容", url=""),
        "topic",
    )
    assert n4["url"] == "https://longbridge.com/topics/45427949"

    # Unsafe schemes rejected
    n5 = _serialize_content_item(
        SimpleNamespace(id="999", title="Bad", description="", url="javascript:alert(1)"),
        "news",
    )
    assert n5["url"] == ""


def test_ai_auto_backtest_verification_and_forward_accuracy_history(tmp_path: Path) -> None:
    """Verify auto-backtest injection into AI analysis and forward accuracy tracking in /api/ai/history."""
    from fastapi.testclient import TestClient

    from cairn.service.ai_service import (
        AiService,
        LLMProvider,
        run_strategy_backtest_benchmark,
    )
    from cairn.web.app import create_app

    settings = CairnSettings(
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)

    # Seed 120 1m bars for 700.HK for initial analysis
    bars_phase1 = _make_volume_price_bars("700.HK", count=120)
    store.save_bars(bars_phase1)

    # 1. Pure unit test of run_strategy_backtest_benchmark
    bt = run_strategy_backtest_benchmark("700.HK", Period.MIN_1, bars_phase1)
    assert bt["bars_count"] == 120
    assert bt["skipped_reason"] is None
    assert len(bt["strategies"]) == 10
    assert bt["strategies"][0]["rank"] == 1
    assert bt["best_strategy"] == bt["strategies"][0]["strategy_type"]

    captured_prompts: list[str] = []

    class _CapturingLLMProvider(LLMProvider):
        provider_id = "fake_llm"
        display_name = "Fake LLM"

        def is_configured(self) -> bool:
            return True

        def resolve_model(self, override: str | None = None) -> str:
            return override or "fake-model-v1"

        def available_models(self) -> list[str]:
            return ["fake-model-v1"]

        def missing_config_hint(self) -> str:
            return ""

        def complete_json_sync(self, prompt: str, **kwargs: Any) -> str:
            return json.dumps({"action": "HOLD", "confidence": 0.5, "sentiment": 0.0, "reason": "hold"})

        async def complete_json_async(self, prompt: str, **kwargs: Any) -> str:
            captured_prompts.append(prompt)
            return json.dumps(
                {
                    "verdict": "BULLISH",
                    "verdict_label": "看多",
                    "confidence": 0.82,
                    "sentiment_score": 0.55,
                    "headline": "量价回测共振看多",
                    "volume_price_diagnosis": "量价健康，回测显示策略表现稳健。",
                    "news_catalysts": [{"impact": "POSITIVE", "point": "业绩超预期"}],
                    "key_levels": {"support": 395.0, "resistance": 420.0},
                    "risks": ["短线波动"],
                    "recommended_strategy": {"type": "vpa_breakout", "reason": "结合回测与量价结构表现稳健"},
                }
            )

    class _EmptyNewsService:
        async def get_symbol_intel(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "symbol": symbol,
                "market": Market.from_symbol(symbol).value,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "news_count": 0,
                "topics_count": 0,
                "news": [],
                "topics": [],
                "market_temperatures": {},
            }

    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
        dist_dir=tmp_path / "nonexistent_dist",
        news_service=_EmptyNewsService(),  # type: ignore[arg-type]
        ai_service=AiService(provider=_CapturingLLMProvider()),
    )
    client = TestClient(app)

    # 2. Run /api/ai/analyze -> auto-runs backtest, injects into prompt, persists record
    r = client.post(
        "/api/ai/analyze",
        json={"symbol": "700.HK", "period": "1m", "days": 7, "auto_sync": False, "run_backtest": True},
    )
    assert r.status_code == 200, r.text
    ad = r.json()
    assert ad["analysis_id"]
    assert ad["backtest_verification"] is not None
    assert len(ad["backtest_verification"]["strategies"]) == 10
    assert ad["backtest_verification"]["recommended_strategy_metrics"]["strategy_type"] == "vpa_breakout"
    assert captured_prompts and "本地内置策略自动回测验证" in captured_prompts[0]

    # 3. Initially no newer bars exist -> history shows PENDING
    h1 = client.get("/api/ai/history", params={"symbol": "700.HK"})
    assert h1.status_code == 200
    hd1 = h1.json()
    assert hd1["summary"]["total_count"] == 1
    assert hd1["summary"]["pending_count"] == 1
    assert hd1["summary"]["evaluated_count"] == 0
    assert hd1["items"][0]["evaluation"]["status"] == "PENDING"

    # Also log a BEARISH analysis at the same base bar & a NEUTRAL one to test HIT/MISS/NEUTRAL math
    base_price = ad["volume_price_snapshot"]["latest_close"]
    base_ts = ad["volume_price_snapshot"]["latest_timestamp"]
    state_db.log_ai_analysis(
        {
            "analysis_id": "bear_test_001",
            "symbol": "700.HK",
            "market": "HK",
            "period": "1m",
            "session": "intraday",
            "provider": "fake_llm",
            "model": "fake-model-v1",
            "thinking_level": "medium",
            "verdict": "BEARISH",
            "verdict_label": "看空",
            "confidence": 0.60,
            "sentiment_score": -0.4,
            "headline": "短线承压看空",
            "base_price": base_price,
            "base_bar_ts": base_ts,
            "recommended_strategy": "vwap_reversion",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    state_db.log_ai_analysis(
        {
            "analysis_id": "neut_test_001",
            "symbol": "700.HK",
            "market": "HK",
            "period": "1m",
            "session": "intraday",
            "provider": "fake_llm",
            "model": "fake-model-v1",
            "thinking_level": "medium",
            "verdict": "NEUTRAL",
            "verdict_label": "中性观望",
            "confidence": 0.50,
            "sentiment_score": 0.0,
            "headline": "震荡观望",
            "base_price": base_price,
            "base_bar_ts": base_ts,
            "recommended_strategy": "ema_cross",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    # 4. Append subsequent higher bars (+5% above base_price, including >24h later for T+1d)
    last_dt = bars_phase1[-1].timestamp
    future_bars = [
        Bar(
            symbol="700.HK",
            market=Market.HK,
            period=Period.MIN_1,
            timestamp=last_dt + timedelta(minutes=i + 1),
            open=base_price * 1.01,
            high=base_price * 1.06,
            low=base_price * 1.005,
            close=base_price * (1.01 + 0.004 * (i + 1)),
            volume=50000,
            raw_volume=50000,
            turnover=base_price * 50000,
        )
        for i in range(10)
    ] + [
        Bar(
            symbol="700.HK",
            market=Market.HK,
            period=Period.MIN_1,
            timestamp=last_dt + timedelta(hours=24),
            open=base_price * 1.04,
            high=base_price * 1.06,
            low=base_price * 1.03,
            close=base_price * 1.05,
            volume=60000,
            raw_volume=60000,
            turnover=base_price * 60000,
        )
    ]
    store.save_bars(bars_phase1 + future_bars)

    h2 = client.get("/api/ai/history", params={"symbol": "700.HK"})
    assert h2.status_code == 200
    hd2 = h2.json()
    assert hd2["summary"]["total_count"] == 3
    assert hd2["summary"]["evaluated_count"] == 3
    assert hd2["summary"]["directional_evaluated_count"] == 2
    assert hd2["summary"]["neutral_evaluated_count"] == 1
    assert hd2["summary"]["hit_count"] == 1
    assert hd2["summary"]["miss_count"] == 1
    assert hd2["summary"]["hit_rate_pct"] == 50.0
    # Only the BULLISH call had confidence >= 0.7 and it HIT -> 100%
    assert hd2["summary"]["high_conf_evaluated_count"] == 1
    assert hd2["summary"]["high_conf_hit_rate_pct"] == 100.0
    assert len(hd2["summary"]["by_model"]) == 1

    by_id = {item["analysis_id"]: item for item in hd2["items"]}
    assert by_id[ad["analysis_id"]]["evaluation"]["status"] == "HIT"
    assert by_id[ad["analysis_id"]]["evaluation"]["latest_return_pct"] == 5.0
    assert by_id[ad["analysis_id"]]["evaluation"]["t1d_return_pct"] == 5.0
    assert by_id["bear_test_001"]["evaluation"]["status"] == "MISS"
    assert by_id["bear_test_001"]["evaluation"]["directional_return_pct"] == -5.0
    assert by_id["neut_test_001"]["evaluation"]["status"] == "NEUTRAL"


async def test_market_temperatures_as_of_historical_lookup() -> None:
    """Historical timeline snapshots (as_of) should populate HK/US/CN market temperatures from history."""
    from cairn.service.news_service import NewsService

    svc = NewsService(auth_service=None)  # type: ignore[arg-type]

    history_by_market = {
        Market.HK: [
            {"date": "2026-11-25", "temperature": 52, "valuation": 34, "sentiment": 70, "description": ""},
            {"date": "2026-11-26", "temperature": 57, "valuation": 36, "sentiment": 78, "description": "适中且保持稳定"},
            {"date": "2026-11-27", "temperature": 61, "valuation": 39, "sentiment": 82, "description": "适中偏暖"},
        ],
        Market.US: [
            {"date": "2026-11-24", "temperature": 49, "valuation": 30, "sentiment": 68, "description": ""},
            {"date": "2026-11-27", "temperature": 54, "valuation": 31, "sentiment": 78, "description": "适中且逐渐上升"},
        ],
        Market.CN: [
            {"date": "2026-11-26", "temperature": 76, "valuation": 60, "sentiment": 85, "description": ""},
        ],
    }

    async def _fake_hist(market: Market, *, days: int = 1095, force_refresh: bool = False):
        return history_by_market[market]

    svc.get_market_temperature_history = _fake_hist  # type: ignore[method-assign]

    snap = await svc.get_market_temperatures(as_of="2026-11-26")
    assert set(snap.keys()) == {"HK", "US", "CN"}
    assert snap["HK"]["temperature"] == 57
    assert snap["HK"]["description"] == "适中且保持稳定"
    assert snap["HK"]["timestamp"] == "2026-11-26T00:00:00+00:00"
    # US has no 11-26 record -> falls back to latest <= 11-26 (11-24) with non-empty regime label
    assert snap["US"]["temperature"] == 49
    assert snap["US"]["timestamp"] == "2026-11-24T00:00:00+00:00"
    assert snap["US"]["description"] == "适中区间"
    # CN 76 -> fallback description "偏热区间"
    assert snap["CN"]["temperature"] == 76
    assert snap["CN"]["description"] == "偏热区间"
