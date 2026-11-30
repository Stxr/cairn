"""Offline unit & integration tests for Jin10 MCP client, daily quota ledger, Jin10Service,
GlobalMarketService fallback, AI macro context fusion, and FastAPI `/api/jin10/*` endpoints.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period
from cairn.data.jin10_mcp import (
    JIN10_PROTOCOL_VERSION,
    Jin10McpClient,
    Jin10NotConfiguredError,
    Jin10ProtocolError,
    Jin10QuotaExceededError,
    Jin10ToolError,
    classify_jin10_code,
)
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.service.ai_service import AiService, LLMProvider
from cairn.service.auth_service import AuthService
from cairn.service.global_market_service import GlobalMarketService
from cairn.service.jin10_service import Jin10Service
from cairn.web.app import create_app


def _sse_response(payload: dict[str, Any], *, status_code: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    body = f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    h = {"content-type": "text/event-stream"}
    if headers:
        h.update(headers)
    return httpx.Response(status_code, text=body, headers=h)


def _make_mock_jin10_transport(
    *,
    recorded_calls: list[dict[str, Any]],
    force_quota_error_tool: str | None = None,
    force_rpc_error_method: str | None = None,
) -> httpx.MockTransport:
    """Simulated Jin10 Streamable HTTP MCP server returning SSE responses with structuredContent."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-jin10-secret-token"
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        req_id = payload.get("id")
        params = payload.get("params") or {}
        recorded_calls.append({"method": method, "params": params, "headers": dict(request.headers)})

        if force_rpc_error_method and method == force_rpc_error_method:
            return _sse_response(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params"}}
            )

        if method == "initialize":
            return _sse_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": JIN10_PROTOCOL_VERSION,
                        "capabilities": {"resources": {}, "tools": {}},
                        "serverInfo": {"name": "jin10-mcp", "title": "金十数据智能开放平台", "version": "1.0.0"},
                    },
                },
                headers={"mcp-session-id": "sess-test-1"},
            )

        if method == "notifications/initialized":
            return httpx.Response(202)

        if method == "tools/list":
            return _sse_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [{"name": "get_quote"}, {"name": "get_kline"}, {"name": "list_flash"}, {"name": "list_calendar"}]
                    },
                }
            )

        if method == "resources/read" and params.get("uri") == "quote://codes":
            codes_payload = {
                "status": 200,
                "message": "",
                "data": [
                    {"code": "XAUUSD", "name": "现货黄金"},
                    {"code": "USDCNH", "name": "美元/人民币"},
                    {"code": "000300", "name": "沪深300"},
                    {"code": "ICBCJCJ", "name": "工行积存金"},
                ],
            }
            return _sse_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": "quote://codes",
                                "mimeType": "application/json",
                                "text": json.dumps(codes_payload, ensure_ascii=False),
                            }
                        ]
                    },
                }
            )

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}

            if force_quota_error_tool and tname == force_quota_error_tool:
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": "今日该工具调用次数已达上限，请明日再试"}],
                        },
                    }
                )

            if tname == "get_quote":
                code = targs.get("code")
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "human text only"}],
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {
                                    "code": code,
                                    "name": "现货黄金" if code == "XAUUSD" else code,
                                    "time": "2026-11-30T23:58:19+08:00",
                                    "open": "3656.40",
                                    "close": "3644.96",
                                    "high": "3704.55",
                                    "low": "3608.57",
                                    "volume": 299052,
                                    "ups_price": "-9.34",
                                    "ups_percent": "-0.26",
                                },
                            },
                        },
                    }
                )

            if tname == "get_kline":
                # Simulate Jin10's descending kline order to verify client normalizes ascending
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {
                                    "code": targs.get("code"),
                                    "name": "现货黄金",
                                    "klines": [
                                        {"time": 1796054340, "open": "3642.1", "high": "3643.0", "low": "3641.5", "close": "3641.8", "volume": 20},
                                        {"time": 1796054280, "open": "3644.2", "high": "3645.1", "low": "3642.0", "close": "3642.1", "volume": 440},
                                        {"time": 1796054220, "open": "3645.0", "high": "3646.2", "low": "3643.4", "close": "3644.2", "volume": 409},
                                    ],
                                },
                            }
                        },
                    }
                )

            if tname == "list_flash":
                assert "offset" not in targs
                cur = targs.get("cursor")
                if cur == "cursor-page-2":
                    items = [{"time": "2026-11-30T23:00:00+08:00", "content": "第二页快讯", "url": "https://flash.jin10.com/detail/2"}]
                    nxt, more = "", False
                else:
                    items = [{"time": "2026-11-30T23:46:46+08:00", "content": "美联储官员发表讲话", "url": "https://flash.jin10.com/detail/1"}]
                    nxt, more = "cursor-page-2", True
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {"items": items, "next_cursor": nxt, "has_more": more},
                            }
                        },
                    }
                )

            if tname == "search_flash":
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {
                                    "items": [
                                        {"time": "2026-11-30T22:07:48+08:00", "content": f"关键词 {targs.get('keyword')} 快讯", "url": "https://flash.jin10.com/detail/3"}
                                    ]
                                },
                            }
                        },
                    }
                )

            if tname in ("list_news", "search_news"):
                assert "offset" not in targs
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {
                                    "items": [
                                        {
                                            "id": "236475",
                                            "title": "美股深度观察",
                                            "introduction": "摘要内容",
                                            "time": "2026-11-30T22:50:06+08:00",
                                            "url": "https://xnews.jin10.com/details/236475",
                                        }
                                    ],
                                    "next_cursor": "news-c2",
                                    "has_more": True,
                                },
                            }
                        },
                    }
                )

            if tname == "get_news":
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": {
                                    "id": str(targs.get("id")),
                                    "title": "美股深度观察",
                                    "introduction": "摘要内容",
                                    "time": "2026-11-30T22:50:06+08:00",
                                    "url": "https://xnews.jin10.com/details/236475",
                                    "content": "完整文章正文内容。",
                                },
                            }
                        },
                    }
                )

            if tname == "list_calendar":
                return _sse_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "structuredContent": {
                                "status": 200,
                                "message": "",
                                "data": [
                                    {
                                        "pub_time": "2026-11-30 21:30",
                                        "star": 5,
                                        "title": "美国非农就业人口(万人)",
                                        "previous": "15.0",
                                        "consensus": "18.0",
                                        "actual": None,
                                        "revised": None,
                                        "affect_txt": "未公布",
                                    },
                                    {
                                        "pub_time": "2026-11-30 09:30",
                                        "star": 3,
                                        "title": "中国官方制造业PMI",
                                        "previous": "49.8",
                                        "consensus": "50.1",
                                        "actual": "50.3",
                                        "revised": None,
                                        "affect_txt": "利多",
                                    },
                                    {
                                        "pub_time": "2026-12-01 07:00",
                                        "star": 1,
                                        "title": "某次要指标",
                                        "previous": "1.0",
                                        "consensus": None,
                                        "actual": None,
                                        "revised": None,
                                        "affect_txt": "未公布",
                                    },
                                ],
                            }
                        },
                    }
                )

        return httpx.Response(400, text="unexpected request")

    return httpx.MockTransport(handler)


def test_jin10_mcp_client_handshake_and_tools() -> None:
    calls: list[dict[str, Any]] = []
    transport = _make_mock_jin10_transport(recorded_calls=calls)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = Jin10McpClient(token="test-jin10-secret-token", client=http_client)
            codes = await client.list_quote_codes()
            assert len(codes) == 4
            assert {c["code"]: c["group"] for c in codes} == {
                "XAUUSD": "commodities",
                "USDCNH": "fx",
                "000300": "indices",
                "ICBCJCJ": "bank_metals",
            }
            # Verify standard handshake ran before resources/read and session id propagated
            assert calls[0]["method"] == "initialize"
            assert calls[0]["params"]["protocolVersion"] == "2025-11-25"
            assert calls[1]["method"] == "notifications/initialized"
            assert calls[2]["method"] == "resources/read"
            assert calls[2]["headers"].get("mcp-session-id") == "sess-test-1"

            q = await client.get_quote("xauusd")
            assert q["code"] == "XAUUSD"
            assert q["close"] == pytest.approx(3644.96)
            assert q["ups_percent"] == pytest.approx(-0.26)

            kl = await client.get_kline("XAUUSD", count=3)
            # Must be normalized to ascending chronological order
            assert [b["time"] for b in kl["klines"]] == [1796054220, 1796054280, 1796054340]

            p1 = await client.list_flash()
            assert p1["has_more"] is True and p1["next_cursor"] == "cursor-page-2"
            p2 = await client.list_flash(cursor=p1["next_cursor"])
            assert p2["has_more"] is False and p2["items"][0]["content"] == "第二页快讯"

            sf = await client.search_flash("黄金")
            assert sf["has_more"] is False and len(sf["items"]) == 1

            art = await client.get_news("236475")
            assert art["content"] == "完整文章正文内容。"

            cal = await client.list_calendar()
            assert len(cal) == 3

    asyncio.run(_run())


def test_jin10_mcp_client_error_handling() -> None:
    calls: list[dict[str, Any]] = []

    async def _run() -> None:
        # Quota exceeded business error (isError=true)
        transport = _make_mock_jin10_transport(recorded_calls=calls, force_quota_error_tool="get_quote")
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = Jin10McpClient(token="test-jin10-secret-token", client=http_client)
            with pytest.raises(Jin10QuotaExceededError):
                await client.get_quote("XAUUSD")

        # JSON-RPC protocol error
        transport2 = _make_mock_jin10_transport(recorded_calls=[], force_rpc_error_method="tools/call")
        async with httpx.AsyncClient(transport=transport2) as http_client:
            client2 = Jin10McpClient(token="test-jin10-secret-token", client=http_client)
            with pytest.raises(Jin10ProtocolError):
                await client2.list_calendar()

    asyncio.run(_run())


def test_state_database_daily_provider_quota_beijing_day(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    day = "2026-12-01"
    assert db.record_provider_tool_call("jin10", "get_quote", budget=2, day_cst=day) == 1
    assert db.record_provider_tool_call("jin10", "get_quote", budget=2, day_cst=day) == 2
    with pytest.raises(QuotaBudgetExceededError):
        db.record_provider_tool_call("jin10", "get_quote", budget=2, day_cst=day)

    # Independent per-tool quota & next day resets cleanly
    assert db.record_provider_tool_call("jin10", "list_flash", budget=2, day_cst=day) == 1
    assert db.record_provider_tool_call("jin10", "get_quote", budget=2, day_cst="2026-12-02") == 1
    usage = db.get_provider_daily_quota("jin10", day_cst=day)
    assert usage["get_quote"]["used"] == 2
    assert usage["list_flash"]["used"] == 1


def test_jin10_service_caching_quota_and_web_api(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    transport = _make_mock_jin10_transport(recorded_calls=calls)
    http_client = httpx.AsyncClient(transport=transport)

    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        JIN10_MCP_ENABLED=True,
        JIN10_MCP_TOKEN="test-jin10-secret-token",
        JIN10_DAILY_TOOL_BUDGET=50,
    )
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    ops_db = OpsLogDatabase(cfg.cairn_data_dir / "cairn_ops.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=tmp_path / ".env")
    jin10_svc = Jin10Service(
        auth_service=auth_svc,
        state_db=db,
        ops_log=ops_db,
        client_factory=lambda token, server_url: Jin10McpClient(
            token=token, server_url=server_url, client=http_client
        ),
    )

    app = create_app(
        settings=cfg,
        state_db=db,
        store=store,
        env_path=tmp_path / ".env",
        auth_service=auth_svc,
        jin10_service=jin10_svc,
        ops_log_db=ops_db,
    )
    client = TestClient(app)

    # 1. Status never leaks raw token
    st = client.get("/api/jin10/status")
    assert st.status_code == 200
    st_json = st.json()
    assert st_json["ready"] is True
    assert "test-jin10-secret-token" not in st.text
    assert st_json["token_hint"].startswith("test")

    # 2. Test connection endpoint (0 tool quota consumed)
    t_res = client.post("/api/jin10/test")
    assert t_res.status_code == 200
    assert t_res.json()["ok"] is True
    assert t_res.json()["quote_codes_count"] == 4

    # 3. Calendar filtering uses 10-min TTL cache (only 1 upstream list_calendar call)
    c1 = client.get("/api/jin10/calendar?min_star=3")
    c2 = client.get("/api/jin10/calendar?min_star=5&keyword=非农")
    assert c1.status_code == 200 and c1.json()["filtered_count"] == 2
    assert c2.status_code == 200 and c2.json()["filtered_count"] == 1
    st_after = client.get("/api/jin10/status").json()
    cal_quota = next(x for x in st_after["tools_quota"] if x["tool"] == "list_calendar")
    assert cal_quota["used"] == 1

    # 4. Flash + News + Detail + Quote + Kline endpoints
    assert client.get("/api/jin10/flash").status_code == 200
    assert client.get("/api/jin10/flash?keyword=黄金").json()["mode"] == "search"
    assert client.get("/api/jin10/news").status_code == 200
    assert client.get("/api/jin10/news/236475").json()["content"] == "完整文章正文内容。"
    assert client.get("/api/jin10/quote?code=XAUUSD").json()["close"] == pytest.approx(3644.96)
    assert len(client.get("/api/jin10/kline?code=XAUUSD&count=3").json()["klines"]) == 3

    # 5. Hot-update config disable blocks subsequent calls with 400
    upd = client.post("/api/jin10/config", json={"enabled": False})
    assert upd.status_code == 200
    assert upd.json()["ready"] is False
    assert client.get("/api/jin10/flash").status_code == 400

    asyncio.run(http_client.aclose())


class _FakeLLMProvider(LLMProvider):
    provider_id = "fake"
    display_name = "Fake LLM"

    def __init__(self) -> None:
        self.last_prompt = ""

    def is_configured(self) -> bool:
        return True

    def resolve_model(self, override: str | None = None) -> str:
        return override or "fake-v1"

    def available_models(self) -> list[str]:
        return ["fake-v1"]

    def missing_config_hint(self) -> str:
        return ""

    def complete_json_sync(self, prompt: str, **kwargs: Any) -> str:
        self.last_prompt = prompt
        return "{}"

    async def complete_json_async(self, prompt: str, **kwargs: Any) -> str:
        self.last_prompt = prompt
        return json.dumps(
            {
                "verdict": "BULLISH",
                "verdict_label": "看多",
                "confidence": 0.78,
                "sentiment_score": 0.6,
                "headline": "宏观与量价共振偏多",
                "volume_price_diagnosis": "放量突破。",
                "news_catalysts": [{"impact": "POSITIVE", "point": "非农前金价走强"}],
                "key_levels": {"support": 100.0, "resistance": 120.0},
                "risks": ["非农数据波动风险"],
                "recommended_strategy": {"type": "vwap_reversion", "reason": "震荡偏强"},
            },
            ensure_ascii=False,
        )


def test_ai_service_fuses_jin10_macro_context() -> None:
    provider = _FakeLLMProvider()
    ai = AiService(provider=provider)
    bar = Bar(
        symbol="AAPL.US",
        market=Market.US,
        period=Period.MIN_5,
        timestamp=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc),
        open=200.0,
        high=202.0,
        low=199.0,
        close=201.5,
        volume=10000,
        raw_volume=10000,
        turnover=2015000.0,
    )
    report = asyncio.run(
        ai.analyze_symbol_intel(
            symbol="AAPL.US",
            period="5m",
            bars=[bar],
            news=[],
            topics=[],
            market_temperatures={},
            macro_context={
                "high_impact_calendar": [{"pub_time": "2026-11-30 21:30", "star": 5, "title": "美国非农就业人口"}],
                "latest_flashes": [{"time": "2026-11-30T23:46:46+08:00", "content": "美联储官员发表鸽派讲话"}],
            },
            run_backtest=False,
        )
    )
    assert report["jin10_calendar_used"] == 1
    assert report["jin10_flashes_used"] == 1
    assert "美国非农就业人口" in provider.last_prompt
    assert "美联储官员发表鸽派讲话" in provider.last_prompt


def test_global_market_service_jin10_fallback(tmp_path: Path) -> None:
    transport = _make_mock_jin10_transport(recorded_calls=[])

    async def _run() -> None:
        async with httpx.AsyncClient(transport=transport) as jin10_http:
            cfg = CairnSettings(
                CAIRN_HOME=tmp_path,
                JIN10_MCP_ENABLED=True,
                JIN10_MCP_TOKEN="test-jin10-secret-token",
            )
            db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
            store = MarketDataStore(cfg.cairn_data_dir, db)
            auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=tmp_path / ".env")
            jin10_svc = Jin10Service(
                auth_service=auth_svc,
                state_db=db,
                client_factory=lambda token, server_url: Jin10McpClient(
                    token=token, server_url=server_url, client=jin10_http
                ),
            )
            # Simulate all public feeds (Eastmoney/Sina/Yahoo) failing
            failing_http = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(503, text="blocked"))
            )
            try:
                gms = GlobalMarketService(http_client=failing_http, jin10_service=jin10_svc)
                quotes = await gms._fetch_live_quotes(force_refresh=True)
                assert gms._last_quote_source == "jin10_mcp"
                assert "122.XAU" in quotes
                assert quotes["122.XAU"]["price"] == pytest.approx(3644.96)
            finally:
                await failing_http.aclose()

    asyncio.run(_run())


def test_classify_jin10_code() -> None:
    assert classify_jin10_code("XAUUSD", "现货黄金") == "commodities"
    assert classify_jin10_code("EURUSD", "欧元/美元") == "fx"
    assert classify_jin10_code("000300", "沪深300") == "indices"
    assert classify_jin10_code("ICBCJCJ", "工行积存金") == "bank_metals"
