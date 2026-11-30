"""Zero-dependency standard MCP Streamable HTTP client for Jin10 Financial Data.

Protocol compliance:
- Standard MCP handshake: `initialize` (2025-11-25) -> `notifications/initialized`
  -> `tools/list` / `resources/list` / `resources/read` / `tools/call`.
- Supports both SSE (`text/event-stream`) and `application/json` responses, plus optional
  `Mcp-Session-Id` & `MCP-Protocol-Version` headers.
- Strictly reads `result.structuredContent` as the machine-readable source of truth
  (`result.content` is only inspected as fallback human-readable error text).
- Strictly sends only declared tool arguments (`cursor` for pagination, never `offset`).
- Uses Cairn's existing `httpx` dependency (Occam's Razor, zero new packages).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

DEFAULT_JIN10_MCP_URL = "https://mcp.jin10.com/mcp"
JIN10_PROTOCOL_VERSION = "2025-11-25"
JIN10_OFFICIAL_DAILY_LIMIT = 1500
JIN10_DEFAULT_DAILY_BUDGET = 1450

JIN10_KNOWN_TOOLS: tuple[str, ...] = (
    "get_quote",
    "get_kline",
    "list_flash",
    "search_flash",
    "list_news",
    "search_news",
    "get_news",
    "list_calendar",
)

JIN10_QUOTA_EXCEEDED_MARKER = "今日该工具调用次数已达上限"


class Jin10McpError(RuntimeError):
    """Base error for Jin10 MCP operations."""


class Jin10NotConfiguredError(Jin10McpError):
    """Raised when Jin10 MCP is disabled or Bearer Token is missing."""


class Jin10ProtocolError(Jin10McpError):
    """Raised on HTTP transport errors or JSON-RPC protocol errors."""

    def __init__(self, message: str, *, rpc_code: int | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.rpc_code = rpc_code
        self.http_status = http_status


class Jin10ToolError(Jin10McpError):
    """Raised when a tool call returns `isError=true` or non-200 structured status."""

    def __init__(self, message: str, *, tool_name: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.status = status


class Jin10QuotaExceededError(Jin10ToolError):
    """Raised when local daily budget or Jin10's 1500/day/tool limit is exceeded."""


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def classify_jin10_code(code: str, name: str = "") -> str:
    """Categorize a `quote://codes` entry into a clean UI/API group."""
    c = code.upper().strip()
    n = name.strip()
    if any(k in n for k in ("工行", "农行", "招行", "民生", "浙商", "积存金")) or c.endswith("JCJ"):
        return "bank_metals"
    if any(
        k in n
        for k in ("黄金", "白银", "铂金", "钯金", "原油", "天然气", "铜")
    ) or c in {
        "XAUUSD",
        "XAGUSD",
        "XPTUSD",
        "XPDUSD",
        "USOIL",
        "UKOIL",
        "NGAS",
        "COPPER",
        "PAXGUSD",
        "XAGXUSD",
        "XPTXUSD",
        "XPDXUSD",
        "USOILX",
        "UKOILX",
        "COPPERXUSD",
    }:
        return "commodities"
    if "/" in n or c in {
        "EURUSD",
        "GBPUSD",
        "USDJPY",
        "USDCNH",
        "USDHKD",
        "USDCHF",
        "USDCAD",
        "AUDUSD",
        "NZDUSD",
    }:
        return "fx"
    return "indices"


def _parse_mcp_http_body(resp: httpx.Response) -> dict[str, Any] | None:
    """Decode an MCP Streamable HTTP response (either `text/event-stream` or `application/json`)."""
    if resp.status_code == 202 or not resp.text.strip():
        return None

    content_type = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        last_json: dict[str, Any] | None = None
        for raw_line in resp.text.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                parsed = json.loads(payload_str)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                last_json = parsed
        if last_json is None:
            raise Jin10ProtocolError(
                f"Jin10 MCP SSE 响应中未解析到有效 JSON-RPC 消息: {resp.text[:200]}",
                http_status=resp.status_code,
            )
        return last_json

    try:
        parsed = resp.json()
    except Exception as exc:
        raise Jin10ProtocolError(
            f"Jin10 MCP 响应不是合法 JSON (HTTP {resp.status_code}): {resp.text[:200]}",
            http_status=resp.status_code,
        ) from exc
    if not isinstance(parsed, dict):
        raise Jin10ProtocolError(
            f"Jin10 MCP JSON-RPC 响应结构异常: {type(parsed).__name__}",
            http_status=resp.status_code,
        )
    return parsed


def _extract_content_text(result: dict[str, Any]) -> str:
    """Extract fallback human-readable text from `result.content` (used for error diagnostics)."""
    parts: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("text"):
            parts.append(str(item["text"]).strip())
    return " ".join(p for p in parts if p)


class Jin10McpClient:
    """Async standard MCP Streamable HTTP client for `https://mcp.jin10.com/mcp`."""

    def __init__(
        self,
        *,
        token: str,
        server_url: str = DEFAULT_JIN10_MCP_URL,
        protocol_version: str = JIN10_PROTOCOL_VERSION,
        timeout_seconds: float = 20.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.token = token.strip()
        self.server_url = (server_url or DEFAULT_JIN10_MCP_URL).strip()
        self.protocol_version = protocol_version
        self.timeout_seconds = timeout_seconds
        self._external_client = client
        self._own_client: httpx.AsyncClient | None = None
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._negotiated_version = protocol_version
        self._session_id: str | None = None
        self._server_info: dict[str, Any] = {}
        self._capabilities: dict[str, Any] = {}
        self._req_seq = 0

    def _next_id(self) -> int:
        self._req_seq += 1
        return self._req_seq

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._own_client is None or self._own_client.is_closed:
            self._own_client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._own_client

    async def aclose(self) -> None:
        if self._own_client is not None and not self._own_client.is_closed:
            await self._own_client.aclose()
        self._own_client = None
        self._initialized = False
        self._session_id = None

    def _build_headers(self, *, include_protocol_version: bool = True) -> dict[str, str]:
        if not self.token:
            raise Jin10NotConfiguredError("未配置 JIN10_MCP_TOKEN，无法连接金十数据 MCP 服务。")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        if include_protocol_version and self._negotiated_version:
            headers["MCP-Protocol-Version"] = self._negotiated_version
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _rpc_post(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        is_notification: bool = False,
        include_protocol_version: bool = True,
    ) -> tuple[dict[str, Any] | None, float]:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not is_notification:
            body["id"] = self._next_id()
        if params is not None:
            body["params"] = params

        client = self._get_http_client()
        t0 = time.perf_counter()
        try:
            resp = await client.post(
                self.server_url,
                headers=self._build_headers(include_protocol_version=include_protocol_version),
                json=body,
            )
        except httpx.HTTPError as exc:
            raise Jin10ProtocolError(f"金十 MCP 网络请求失败 ({method}): {exc}") from exc
        latency_ms = (time.perf_counter() - t0) * 1000.0

        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid.strip()

        if resp.status_code >= 400:
            detail = resp.text.strip()[:240]
            if resp.status_code in (401, 403):
                raise Jin10ProtocolError(
                    f"金十 MCP 鉴权失败 (HTTP {resp.status_code})，请检查 JIN10_MCP_TOKEN 是否有效。",
                    http_status=resp.status_code,
                )
            raise Jin10ProtocolError(
                f"金十 MCP HTTP {resp.status_code} ({method}): {detail}",
                http_status=resp.status_code,
            )

        parsed = _parse_mcp_http_body(resp)
        if parsed is not None and "error" in parsed and parsed["error"]:
            err = parsed["error"]
            if isinstance(err, dict):
                code = err.get("code")
                msg = str(err.get("message") or err)
                raise Jin10ProtocolError(
                    f"金十 MCP 协议错误 ({method}, code={code}): {msg}",
                    rpc_code=int(code) if isinstance(code, int) else None,
                    http_status=resp.status_code,
                )
            raise Jin10ProtocolError(
                f"金十 MCP 协议错误 ({method}): {err}",
                http_status=resp.status_code,
            )
        return parsed, latency_ms

    async def initialize(self, *, force: bool = False) -> dict[str, Any]:
        """Run standard MCP handshake: `initialize` -> `notifications/initialized`."""
        if self._initialized and not force:
            return {
                "protocol_version": self._negotiated_version,
                "server_info": self._server_info,
                "capabilities": self._capabilities,
            }
        async with self._init_lock:
            if self._initialized and not force:
                return {
                    "protocol_version": self._negotiated_version,
                    "server_info": self._server_info,
                    "capabilities": self._capabilities,
                }
            if force:
                self._session_id = None
                self._initialized = False

            parsed, init_ms = await self._rpc_post(
                "initialize",
                {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "cairn", "version": "0.2.0"},
                },
                include_protocol_version=False,
            )
            result = (parsed or {}).get("result") or {}
            if not isinstance(result, dict):
                raise Jin10ProtocolError("金十 MCP initialize 未返回合法 result")
            self._negotiated_version = str(result.get("protocolVersion") or self.protocol_version)
            self._server_info = dict(result.get("serverInfo") or {})
            self._capabilities = dict(result.get("capabilities") or {})

            # Standard MCP notification completing the handshake
            await self._rpc_post("notifications/initialized", is_notification=True)
            self._initialized = True
            return {
                "protocol_version": self._negotiated_version,
                "server_info": self._server_info,
                "capabilities": self._capabilities,
                "init_latency_ms": round(init_ms, 1),
            }

    async def list_tools(self) -> list[dict[str, Any]]:
        await self.initialize()
        parsed, _ = await self._rpc_post("tools/list", {})
        result = (parsed or {}).get("result") or {}
        tools = result.get("tools") or []
        return [dict(t) for t in tools if isinstance(t, dict)]

    async def list_resources(self) -> list[dict[str, Any]]:
        await self.initialize()
        parsed, _ = await self._rpc_post("resources/list", {})
        result = (parsed or {}).get("result") or {}
        resources = result.get("resources") or []
        return [dict(r) for r in resources if isinstance(r, dict)]

    async def read_resource(self, uri: str) -> dict[str, Any]:
        await self.initialize()
        parsed, _ = await self._rpc_post("resources/read", {"uri": uri})
        result = (parsed or {}).get("result") or {}
        if not isinstance(result, dict):
            raise Jin10ProtocolError(f"resources/read({uri}) 返回结构异常")
        return result

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call an MCP tool and return `result.structuredContent` (validated)."""
        await self.initialize()
        clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}
        parsed, _ = await self._rpc_post(
            "tools/call",
            {"name": name, "arguments": clean_args},
        )
        result = (parsed or {}).get("result")
        if not isinstance(result, dict):
            raise Jin10ProtocolError(f"tools/call({name}) 未返回合法 result")

        structured = result.get("structuredContent")
        is_error = bool(result.get("isError", False))

        if is_error:
            err_msg = ""
            if isinstance(structured, dict) and structured.get("message"):
                err_msg = str(structured["message"])
            if not err_msg:
                err_msg = _extract_content_text(result) or f"工具 {name} 返回业务错误"
            status_code = structured.get("status") if isinstance(structured, dict) else None
            if JIN10_QUOTA_EXCEEDED_MARKER in err_msg:
                raise Jin10QuotaExceededError(err_msg, tool_name=name, status=status_code)
            raise Jin10ToolError(err_msg, tool_name=name, status=status_code)

        if not isinstance(structured, dict):
            raise Jin10ProtocolError(
                f"金十 MCP 工具 {name} 未返回 structuredContent，拒绝降级解析纯文本。"
            )

        status_val = structured.get("status")
        if status_val is not None and int(status_val) != 200:
            msg = str(structured.get("message") or f"工具 {name} 返回状态码 {status_val}")
            if JIN10_QUOTA_EXCEEDED_MARKER in msg:
                raise Jin10QuotaExceededError(msg, tool_name=name, status=int(status_val))
            raise Jin10ToolError(msg, tool_name=name, status=int(status_val))

        return structured

    # --- High-level typed wrappers matching the verified Jin10 MCP contract ---

    async def list_quote_codes(self) -> list[dict[str, str]]:
        """Read `quote://codes` resource and return normalized categorized symbol list."""
        result = await self.read_resource("quote://codes")
        contents = result.get("contents") or []
        if not contents or not isinstance(contents[0], dict):
            raise Jin10ProtocolError("quote://codes 返回为空")
        raw_text = str(contents[0].get("text") or "").strip()
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise Jin10ProtocolError(f"quote://codes JSON 解析失败: {exc}") from exc

        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []
        out: list[dict[str, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = str(row.get("code") or "").strip()
            name = str(row.get("name") or "").strip()
            if not code:
                continue
            out.append(
                {
                    "code": code,
                    "name": name,
                    "group": classify_jin10_code(code, name),
                }
            )
        out.sort(key=lambda x: (x["group"], x["code"]))
        return out

    async def get_quote(self, code: str) -> dict[str, Any]:
        """Fetch real-time quote for a verified Jin10 symbol code (e.g. `XAUUSD`)."""
        norm = code.strip().upper()
        if not norm:
            raise ValueError("行情品种代码不能为空")
        sc = await self.call_tool("get_quote", {"code": norm})
        data = sc.get("data")
        if not isinstance(data, dict):
            raise Jin10ToolError(f"未找到品种 {norm} 的实时行情", tool_name="get_quote")
        close_f = _safe_float(data.get("close"))
        open_f = _safe_float(data.get("open"))
        high_f = _safe_float(data.get("high"))
        low_f = _safe_float(data.get("low"))
        ups_price_f = _safe_float(data.get("ups_price"))
        ups_pct_f = _safe_float(data.get("ups_percent"))
        return {
            "code": str(data.get("code") or norm),
            "name": str(data.get("name") or norm),
            "time": str(data.get("time") or ""),
            "open": open_f,
            "high": high_f,
            "low": low_f,
            "close": close_f,
            "volume": _safe_int(data.get("volume"), 0),
            "ups_price": ups_price_f,
            "ups_percent": ups_pct_f,
            "raw": data,
        }

    async def get_kline(
        self,
        code: str,
        *,
        start_time: int | None = None,
        count: int | None = None,
    ) -> dict[str, Any]:
        """Fetch recent 1-minute K-lines (up to 100 bars within last 24 hours).

        Normalizes bar order to ascending chronological order (Jin10 returns descending).
        """
        norm = code.strip().upper()
        if not norm:
            raise ValueError("行情品种代码不能为空")
        args: dict[str, Any] = {"code": norm}
        if start_time is not None:
            args["time"] = int(start_time)
        if count is not None:
            args["count"] = max(1, min(int(count), 100))

        sc = await self.call_tool("get_kline", args)
        data = sc.get("data")
        if not isinstance(data, dict):
            raise Jin10ToolError(f"未找到品种 {norm} 的 K 线数据", tool_name="get_kline")

        raw_klines = data.get("klines") or []
        bars_by_ts: dict[int, dict[str, Any]] = {}
        for row in raw_klines:
            if not isinstance(row, dict):
                continue
            ts = _safe_int(row.get("time"), 0)
            o = _safe_float(row.get("open"))
            h = _safe_float(row.get("high"))
            l = _safe_float(row.get("low"))
            c = _safe_float(row.get("close"))
            if ts <= 0 or o is None or h is None or l is None or c is None:
                continue
            bars_by_ts[ts] = {
                "time": ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": max(0, _safe_int(row.get("volume"), 0)),
            }
        ordered = [bars_by_ts[k] for k in sorted(bars_by_ts.keys())]
        return {
            "code": str(data.get("code") or norm),
            "name": str(data.get("name") or norm),
            "period": "1m",
            "klines": ordered,
        }

    async def list_flash(self, *, cursor: str | None = None) -> dict[str, Any]:
        """Fetch paginated 7x24 flash wire list using `cursor`."""
        args: dict[str, Any] = {}
        if cursor and cursor.strip():
            args["cursor"] = cursor.strip()
        sc = await self.call_tool("list_flash", args)
        data = sc.get("data") or {}
        items = [dict(it) for it in (data.get("items") or []) if isinstance(it, dict)]
        return {
            "items": items,
            "next_cursor": str(data.get("next_cursor") or ""),
            "has_more": bool(data.get("has_more", False)),
        }

    async def search_flash(self, keyword: str) -> dict[str, Any]:
        """Search flashes by keyword (returns up to 150 items, no pagination)."""
        kw = keyword.strip()
        if not kw:
            raise ValueError("搜索关键词不能为空")
        sc = await self.call_tool("search_flash", {"keyword": kw})
        data = sc.get("data") or {}
        items = [dict(it) for it in (data.get("items") or []) if isinstance(it, dict)]
        return {
            "keyword": kw,
            "items": items,
            "next_cursor": "",
            "has_more": False,
        }

    async def list_news(self, *, cursor: str | None = None) -> dict[str, Any]:
        """Fetch paginated in-depth news article list using `cursor`."""
        args: dict[str, Any] = {}
        if cursor and cursor.strip():
            args["cursor"] = cursor.strip()
        sc = await self.call_tool("list_news", args)
        data = sc.get("data") or {}
        items = [dict(it) for it in (data.get("items") or []) if isinstance(it, dict)]
        return {
            "items": items,
            "next_cursor": str(data.get("next_cursor") or ""),
            "has_more": bool(data.get("has_more", False)),
        }

    async def search_news(self, keyword: str, *, cursor: str | None = None) -> dict[str, Any]:
        """Search in-depth news articles by keyword with `cursor` pagination."""
        kw = keyword.strip()
        if not kw:
            raise ValueError("搜索关键词不能为空")
        args: dict[str, Any] = {"keyword": kw}
        if cursor and cursor.strip():
            args["cursor"] = cursor.strip()
        sc = await self.call_tool("search_news", args)
        data = sc.get("data") or {}
        items = [dict(it) for it in (data.get("items") or []) if isinstance(it, dict)]
        return {
            "keyword": kw,
            "items": items,
            "next_cursor": str(data.get("next_cursor") or ""),
            "has_more": bool(data.get("has_more", False)),
        }

    async def get_news(self, news_id: str) -> dict[str, Any]:
        """Fetch full text detail of a single Jin10 news article."""
        nid = str(news_id).strip()
        if not nid:
            raise ValueError("文章 ID 不能为空")
        sc = await self.call_tool("get_news", {"id": nid})
        data = sc.get("data")
        if not isinstance(data, dict):
            raise Jin10ToolError(f"未找到文章 ID={nid}", tool_name="get_news")
        return {
            "id": str(data.get("id") or nid),
            "title": str(data.get("title") or ""),
            "introduction": str(data.get("introduction") or ""),
            "time": str(data.get("time") or ""),
            "url": str(data.get("url") or ""),
            "content": str(data.get("content") or ""),
        }

    async def list_calendar(self) -> list[dict[str, Any]]:
        """Fetch the current calendar week's global economic calendar."""
        sc = await self.call_tool("list_calendar", {})
        raw = sc.get("data")
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            out.append(
                {
                    "pub_time": str(item.get("pub_time") or ""),
                    "star": _safe_int(item.get("star"), 1),
                    "title": str(item.get("title") or ""),
                    "previous": item.get("previous"),
                    "consensus": item.get("consensus"),
                    "actual": item.get("actual"),
                    "revised": item.get("revised"),
                    "affect_txt": str(item.get("affect_txt") or ""),
                }
            )
        return out
