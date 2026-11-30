"""Unified Jin10 Financial Data MCP application service shared by Web, CLI, AI, and GlobalMarkets.

Responsibilities:
- Wraps `Jin10McpClient` with per-endpoint in-memory TTL caching to minimize API consumption.
- Enforces persistent Beijing-day per-tool quota budgets via `StateDatabase.provider_daily_quota`
  (Jin10 official cap: 1500 calls/day/tool, no HTTP rate-limit headers returned).
- Records upstream errors to `OpsLogDatabase` (`source="jin10_mcp"`) for unified Ops Center visibility.
- Supplies filtered weekly economic calendar, 7x24 flash wire, deep articles, macro quotes/1m klines,
  and compact macro briefings for `AiService`.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from cairn.core.config import CairnSettings
from cairn.core.models import Market
from cairn.data.jin10_mcp import (
    DEFAULT_JIN10_MCP_URL,
    JIN10_DEFAULT_DAILY_BUDGET,
    JIN10_KNOWN_TOOLS,
    JIN10_OFFICIAL_DAILY_LIMIT,
    JIN10_PROTOCOL_VERSION,
    Jin10McpClient,
    Jin10NotConfiguredError,
    Jin10QuotaExceededError,
)
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.service.auth_service import AuthService

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_MACRO_QUOTE_CODES: tuple[str, ...] = (
    "XAUUSD",
    "XAGUSD",
    "USOIL",
    "UKOIL",
    "COPPER",
    "USDCNH",
    "USDJPY",
    "EURUSD",
)

JIN10_GROUP_LABELS: dict[str, str] = {
    "commodities": "贵金属与大宗",
    "fx": "主流外汇",
    "indices": "全球股指",
    "bank_metals": "银行账户与积存金",
}


def _mask_token(token: str) -> str:
    s = token.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}…{s[-4:]}"


def _parse_calendar_dt(pub_time: str) -> datetime | None:
    raw = pub_time.strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[: len(fmt) + 2].strip(), fmt).replace(tzinfo=BEIJING_TZ)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=BEIJING_TZ)
    except ValueError:
        return None


class Jin10Service:
    """Application service for Jin10 MCP data with TTL cache & SQLite daily quota ledger."""

    def __init__(
        self,
        *,
        auth_service: AuthService,
        state_db: StateDatabase,
        ops_log: OpsLogDatabase | None = None,
        client_factory: Any | None = None,
    ) -> None:
        self.auth_service = auth_service
        self.state_db = state_db
        self._ops_log = ops_log
        self._client_factory = client_factory

        self._client: Jin10McpClient | None = None
        self._client_key: tuple[str, str] | None = None
        self._lock = asyncio.Lock()

        # In-memory TTL caches: key -> (monotonic_ts, value)
        self._codes_cache: tuple[float, list[dict[str, str]]] | None = None
        self._calendar_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._quote_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._kline_cache: dict[tuple[str, int | None, int], tuple[float, dict[str, Any]]] = {}
        self._flash_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._flash_search_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._news_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._news_search_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._news_detail_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _settings(self) -> CairnSettings:
        return self.auth_service.settings

    def _resolve_token(self) -> str:
        s = self._settings()
        return s.jin10_mcp_token.strip() or os.environ.get("JIN10_MCP_TOKEN", "").strip()

    def _resolve_url(self) -> str:
        s = self._settings()
        return (s.jin10_mcp_url or "").strip() or os.environ.get("JIN10_MCP_URL", "").strip() or DEFAULT_JIN10_MCP_URL

    def _resolve_budget(self) -> int:
        raw = int(self._settings().jin10_daily_tool_budget or JIN10_DEFAULT_DAILY_BUDGET)
        return max(1, min(raw, JIN10_OFFICIAL_DAILY_LIMIT))

    def is_ready(self) -> bool:
        return bool(self._settings().jin10_mcp_enabled and self._resolve_token())

    def reset_clients(self) -> None:
        """Reset cached MCP client & short-lived caches after `.env` hot-reload."""
        self._client = None
        self._client_key = None
        self._codes_cache = None
        self._calendar_cache = None
        self._quote_cache.clear()
        self._kline_cache.clear()
        self._flash_cache.clear()
        self._flash_search_cache.clear()
        self._news_cache.clear()
        self._news_search_cache.clear()

    def _get_client(self) -> Jin10McpClient:
        if not self._settings().jin10_mcp_enabled:
            raise Jin10NotConfiguredError("金十数据 MCP 已在配置中停用，可在「连接与体检」页重新开启。")
        token = self._resolve_token()
        if not token:
            raise Jin10NotConfiguredError(
                "未配置 JIN10_MCP_TOKEN，请在「连接与体检」页或 ~/.cairn/.env 中填入 Bearer Token。"
            )
        url = self._resolve_url()
        key = (url, token)
        if self._client is None or self._client_key != key:
            if self._client_factory is not None:
                self._client = self._client_factory(token=token, server_url=url)
            else:
                self._client = Jin10McpClient(token=token, server_url=url)
            self._client_key = key
        return self._client

    def _consume_daily_budget(self, tool_name: str) -> int:
        budget = self._resolve_budget()
        try:
            return self.state_db.record_provider_tool_call("jin10", tool_name, budget=budget)
        except QuotaBudgetExceededError as exc:
            raise Jin10QuotaExceededError(
                f"本地配额保护已触发：{tool_name} 今日调用已达安全上限 {budget}/{JIN10_OFFICIAL_DAILY_LIMIT}（北京时间次日 00:00 重置）。",
                tool_name=tool_name,
            ) from exc

    def _log_error(self, endpoint: str, exc: Exception, *, context: dict[str, Any] | None = None) -> None:
        if self._ops_log is None:
            return
        self._ops_log.safe_record_api_error(
            source="jin10_mcp",
            endpoint=endpoint,
            method="POST",
            status_code=getattr(exc, "http_status", None),
            error_type=type(exc).__name__,
            message=str(exc),
            context=context or {},
        )

    def get_status(self) -> dict[str, Any]:
        """Return safe Jin10 connection config and today's Beijing-day per-tool quota ledger."""
        s = self._settings()
        token = self._resolve_token()
        enabled = bool(s.jin10_mcp_enabled)
        configured = bool(token)
        day_cst = self.state_db.current_beijing_day()
        budget = self._resolve_budget()
        raw_usage = self.state_db.get_provider_daily_quota("jin10", day_cst=day_cst)

        tools_quota: list[dict[str, Any]] = []
        total_used = 0
        for tool_name in JIN10_KNOWN_TOOLS:
            rec = raw_usage.get(tool_name) or {}
            used = int(rec.get("used", 0))
            total_used += used
            tools_quota.append(
                {
                    "tool": tool_name,
                    "used": used,
                    "budget": budget,
                    "official_limit": JIN10_OFFICIAL_DAILY_LIMIT,
                    "remaining": max(0, budget - used),
                    "last_called_at": rec.get("last_called_at") or None,
                }
            )

        return {
            "enabled": enabled,
            "configured": configured,
            "ready": enabled and configured,
            "server_url": self._resolve_url(),
            "protocol_version": JIN10_PROTOCOL_VERSION,
            "token_hint": _mask_token(token),
            "day_cst": day_cst,
            "daily_budget_per_tool": budget,
            "official_limit_per_tool": JIN10_OFFICIAL_DAILY_LIMIT,
            "total_calls_today": total_used,
            "tools_quota": tools_quota,
        }

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        token: str | None = None,
        server_url: str | None = None,
        daily_budget: int | None = None,
    ) -> dict[str, Any]:
        """Persist Jin10 MCP config to `~/.cairn/.env` via AuthService and hot-reload."""
        self.auth_service.update_jin10_config(
            enabled=enabled,
            token=token,
            server_url=server_url,
            daily_budget=daily_budget,
        )
        self.reset_clients()
        return self.get_status()

    async def test_connection(self) -> dict[str, Any]:
        """Run standard MCP handshake + `tools/list` + `quote://codes` probe (0 tool quota consumed)."""
        client = self._get_client()
        t0 = time.perf_counter()
        try:
            init_info = await client.initialize(force=True)
            tools = await client.list_tools()
            codes = await client.list_quote_codes()
            self._codes_cache = (time.monotonic(), codes)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "server_url": self._resolve_url(),
                "protocol_version": init_info.get("protocol_version", JIN10_PROTOCOL_VERSION),
                "server_info": init_info.get("server_info", {}),
                "tools_count": len(tools),
                "tool_names": [str(t.get("name", "")) for t in tools if t.get("name")],
                "quote_codes_count": len(codes),
                "latency_ms": elapsed_ms,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:
            self._log_error("initialize/test", exc)
            raise

    async def get_codes(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Return all supported Jin10 quote codes (24h TTL cache; zero tool quota)."""
        now = time.monotonic()
        if not force_refresh and self._codes_cache is not None and (now - self._codes_cache[0]) < 86400.0:
            codes = self._codes_cache[1]
        else:
            client = self._get_client()
            try:
                codes = await client.list_quote_codes()
            except Exception as exc:
                self._log_error("resources/read:quote://codes", exc)
                raise
            self._codes_cache = (time.monotonic(), codes)

        counts: dict[str, int] = {}
        for item in codes:
            g = item.get("group", "indices")
            counts[g] = counts.get(g, 0) + 1
        return {
            "total": len(codes),
            "groups": [
                {"id": gid, "label": JIN10_GROUP_LABELS.get(gid, gid), "count": counts.get(gid, 0)}
                for gid in ("commodities", "fx", "indices", "bank_metals")
                if counts.get(gid, 0) > 0
            ],
            "codes": codes,
        }

    async def get_quote(self, code: str, *, force_refresh: bool = False) -> dict[str, Any]:
        norm = code.strip().upper()
        now = time.monotonic()
        cached = self._quote_cache.get(norm)
        if not force_refresh and cached is not None and (now - cached[0]) < 15.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("get_quote")
        try:
            item = await client.get_quote(norm)
        except Exception as exc:
            self._log_error("tools/call:get_quote", exc, context={"code": norm})
            raise
        self._quote_cache[norm] = (time.monotonic(), item)
        return item

    async def get_quotes_batch(
        self,
        codes: list[str] | tuple[str, ...] | None = None,
        *,
        force_refresh: bool = False,
        max_concurrency: int = 4,
    ) -> list[dict[str, Any]]:
        """Best-effort concurrent quote fetch for a list of Jin10 codes (cached 15s each)."""
        target = [c.strip().upper() for c in (codes or DEFAULT_MACRO_QUOTE_CODES) if c.strip()]
        if not target:
            return []
        sem = asyncio.Semaphore(max(1, min(max_concurrency, 6)))
        results: dict[str, dict[str, Any]] = {}

        async def _one(code: str) -> None:
            async with sem:
                try:
                    results[code] = await self.get_quote(code, force_refresh=force_refresh)
                except Exception:
                    return

        await asyncio.gather(*(_one(c) for c in target))
        return [results[c] for c in target if c in results]

    async def get_kline(
        self,
        code: str,
        *,
        start_time: int | None = None,
        count: int = 100,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        norm = code.strip().upper()
        eff_count = max(1, min(int(count), 100))
        cache_key = (norm, start_time, eff_count)
        now = time.monotonic()
        cached = self._kline_cache.get(cache_key)
        if not force_refresh and cached is not None and (now - cached[0]) < 30.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("get_kline")
        try:
            res = await client.get_kline(norm, start_time=start_time, count=eff_count)
        except Exception as exc:
            self._log_error("tools/call:get_kline", exc, context={"code": norm, "count": eff_count})
            raise
        self._kline_cache[cache_key] = (time.monotonic(), res)
        return res

    async def list_flash(
        self,
        *,
        cursor: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        key = (cursor or "").strip()
        ttl = 30.0 if not key else 120.0
        now = time.monotonic()
        cached = self._flash_cache.get(key)
        if not force_refresh and cached is not None and (now - cached[0]) < ttl:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("list_flash")
        try:
            res = await client.list_flash(cursor=key or None)
        except Exception as exc:
            self._log_error("tools/call:list_flash", exc, context={"cursor": key})
            raise
        if len(self._flash_cache) > 80:
            self._flash_cache.clear()
        self._flash_cache[key] = (time.monotonic(), res)
        return res

    async def search_flash(
        self,
        keyword: str,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        kw = keyword.strip()
        now = time.monotonic()
        cached = self._flash_search_cache.get(kw)
        if not force_refresh and cached is not None and (now - cached[0]) < 60.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("search_flash")
        try:
            res = await client.search_flash(kw)
        except Exception as exc:
            self._log_error("tools/call:search_flash", exc, context={"keyword": kw})
            raise
        if len(self._flash_search_cache) > 60:
            self._flash_search_cache.clear()
        self._flash_search_cache[kw] = (time.monotonic(), res)
        return res

    async def list_news(
        self,
        *,
        cursor: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        key = (cursor or "").strip()
        now = time.monotonic()
        cached = self._news_cache.get(key)
        if not force_refresh and cached is not None and (now - cached[0]) < 120.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("list_news")
        try:
            res = await client.list_news(cursor=key or None)
        except Exception as exc:
            self._log_error("tools/call:list_news", exc, context={"cursor": key})
            raise
        if len(self._news_cache) > 60:
            self._news_cache.clear()
        self._news_cache[key] = (time.monotonic(), res)
        return res

    async def search_news(
        self,
        keyword: str,
        *,
        cursor: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        kw = keyword.strip()
        cur = (cursor or "").strip()
        cache_key = (kw, cur)
        now = time.monotonic()
        cached = self._news_search_cache.get(cache_key)
        if not force_refresh and cached is not None and (now - cached[0]) < 120.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("search_news")
        try:
            res = await client.search_news(kw, cursor=cur or None)
        except Exception as exc:
            self._log_error("tools/call:search_news", exc, context={"keyword": kw, "cursor": cur})
            raise
        if len(self._news_search_cache) > 60:
            self._news_search_cache.clear()
        self._news_search_cache[cache_key] = (time.monotonic(), res)
        return res

    async def get_news(self, news_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        nid = str(news_id).strip()
        now = time.monotonic()
        cached = self._news_detail_cache.get(nid)
        if not force_refresh and cached is not None and (now - cached[0]) < 1800.0:
            return cached[1]

        client = self._get_client()
        self._consume_daily_budget("get_news")
        try:
            res = await client.get_news(nid)
        except Exception as exc:
            self._log_error("tools/call:get_news", exc, context={"id": nid})
            raise
        if len(self._news_detail_cache) > 120:
            self._news_detail_cache.clear()
        self._news_detail_cache[nid] = (time.monotonic(), res)
        return res

    async def get_calendar(
        self,
        *,
        min_star: int = 1,
        date_filter: str | None = None,
        keyword: str | None = None,
        upcoming_only: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch this week's economic calendar (10-min TTL) with zero-cost local filtering."""
        now_mono = time.monotonic()
        if not force_refresh and self._calendar_cache is not None and (now_mono - self._calendar_cache[0]) < 600.0:
            all_items = self._calendar_cache[1]
        else:
            client = self._get_client()
            self._consume_daily_budget("list_calendar")
            try:
                all_items = await client.list_calendar()
            except Exception as exc:
                self._log_error("tools/call:list_calendar", exc)
                raise
            all_items.sort(key=lambda x: str(x.get("pub_time") or ""))
            self._calendar_cache = (time.monotonic(), all_items)

        now_bj = datetime.now(BEIJING_TZ)
        dates_available = sorted({str(it.get("pub_time") or "")[:10] for it in all_items if len(str(it.get("pub_time") or "")) >= 10})

        high_impact_total = 0
        upcoming_high_impact = 0
        filtered: list[dict[str, Any]] = []
        kw_low = (keyword or "").strip().lower()
        date_key = (date_filter or "").strip()[:10]
        eff_min_star = max(1, min(int(min_star), 5))

        for it in all_items:
            star = int(it.get("star") or 1)
            pub_time = str(it.get("pub_time") or "")
            actual = it.get("actual")
            pub_dt = _parse_calendar_dt(pub_time)
            is_upcoming = (actual is None or str(actual).strip() == "") and (
                pub_dt is None or pub_dt >= now_bj
            )
            if star >= 3:
                high_impact_total += 1
                if is_upcoming:
                    upcoming_high_impact += 1

            if star < eff_min_star:
                continue
            if date_key and not pub_time.startswith(date_key):
                continue
            if upcoming_only and not is_upcoming:
                continue
            if kw_low and kw_low not in str(it.get("title") or "").lower():
                continue
            filtered.append({**it, "is_upcoming": is_upcoming})

        return {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "today_cst": now_bj.strftime("%Y-%m-%d"),
            "total_week_count": len(all_items),
            "filtered_count": len(filtered),
            "high_impact_count": high_impact_total,
            "upcoming_high_impact_count": upcoming_high_impact,
            "dates": dates_available,
            "items": filtered,
        }

    async def build_ai_macro_context(
        self,
        *,
        symbol: str,
        market: Market | None = None,
    ) -> dict[str, Any] | None:
        """Build a compact, cached macro briefing (calendar + 7x24 flashes) for `AiService`.

        Best-effort: returns None when Jin10 is disabled/unconfigured or upstream fails.
        """
        if not self.is_ready():
            return None

        cal_items: list[dict[str, Any]] = []
        flash_items: list[dict[str, Any]] = []

        try:
            cal = await self.get_calendar(min_star=3)
            # Prioritize upcoming 3+ star events and most recent released 3+ star events
            upcoming = [it for it in cal["items"] if it.get("is_upcoming")][:6]
            released = [it for it in cal["items"] if not it.get("is_upcoming")][-6:]
            cal_items = [
                {
                    "pub_time": it["pub_time"],
                    "star": it["star"],
                    "title": it["title"],
                    "previous": it["previous"],
                    "consensus": it["consensus"],
                    "actual": it["actual"],
                    "affect": it["affect_txt"],
                }
                for it in (released + upcoming)
            ]
        except Exception:
            cal_items = []

        try:
            fl = await self.list_flash()
            flash_items = [
                {
                    "time": str(it.get("time") or "")[:19],
                    "content": str(it.get("content") or "")[:160],
                }
                for it in (fl.get("items") or [])[:8]
            ]
        except Exception:
            flash_items = []

        if not cal_items and not flash_items:
            return None

        return {
            "source": "jin10_mcp",
            "symbol": symbol.upper(),
            "market": market.value if market else None,
            "high_impact_calendar": cal_items,
            "latest_flashes": flash_items,
        }
