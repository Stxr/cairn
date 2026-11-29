"""Longbridge news, community topics, and market temperature service with TTL caching."""

from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from longbridge.openapi import AsyncContentContext, AsyncQuoteContext, Market as LbMarket

from cairn.core.models import Market
from cairn.service.auth_service import AuthService

MARKET_TO_LB: dict[Market, Any] = {
    Market.HK: LbMarket.HK,
    Market.US: LbMarket.US,
    Market.CN: LbMarket.CN,
}


def _to_utc_iso(dt: Any) -> str:
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            # Longbridge SDK 5.5 returns naive datetime in local OS timezone
            return dt.astimezone(timezone.utc).isoformat()
        return dt.astimezone(timezone.utc).isoformat()
    if dt:
        return str(dt)
    return datetime.now(timezone.utc).isoformat()


def _normalize_content_url(raw_url: Any, item_id: str, kind: str) -> str:
    url = str(raw_url or "").strip()
    if url:
        if url.startswith(("http://", "https://")):
            return url
        if url.startswith("//"):
            return f"https:{url}"
        if url.startswith("/"):
            return f"https://longbridge.com{url}"
        return ""
    if item_id:
        path = "news" if kind == "news" else "topics"
        return f"https://longbridge.com/{path}/{item_id}"
    return ""


def _serialize_content_item(item: Any, kind: str) -> dict[str, Any]:
    item_id = str(getattr(item, "id", "") or "").strip()
    return {
        "id": item_id,
        "kind": kind,
        "title": str(getattr(item, "title", "") or ""),
        "description": str(getattr(item, "description", "") or ""),
        "url": _normalize_content_url(getattr(item, "url", None), item_id, kind),
        "published_at": _to_utc_iso(getattr(item, "published_at", None)),
        "comments_count": int(getattr(item, "comments_count", 0) or 0),
        "likes_count": int(getattr(item, "likes_count", 0) or 0),
        "shares_count": int(getattr(item, "shares_count", 0) or 0),
    }


def _temperature_fallback_desc(temp: int) -> str:
    if temp >= 75:
        return "偏热区间"
    if temp >= 55:
        return "适中偏暖"
    if temp >= 35:
        return "适中区间"
    return "偏冷区间"


def _serialize_market_temp(market: Market, temp: Any) -> dict[str, Any]:
    return {
        "market": market.value,
        "temperature": int(getattr(temp, "temperature", 0) or 0),
        "valuation": int(getattr(temp, "valuation", 0) or 0),
        "sentiment": int(getattr(temp, "sentiment", 0) or 0),
        "description": str(getattr(temp, "description", "") or ""),
        "timestamp": _to_utc_iso(getattr(temp, "timestamp", None)),
    }


class NewsService:
    """Fetches Longbridge news, community discussion topics, and market temperature over HTTP."""

    def __init__(
        self,
        *,
        auth_service: AuthService,
        ttl_seconds: float = 180.0,
    ) -> None:
        self.auth_service = auth_service
        self.ttl_seconds = ttl_seconds
        self._lock = asyncio.Lock()
        self._content_ctx: AsyncContentContext | None = None
        self._quote_ctx: AsyncQuoteContext | None = None
        self._news_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._topics_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._temp_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._temp_hist_cache: dict[tuple[str, int], tuple[float, list[dict[str, Any]]]] = {}
        self._temp_hist_lock = asyncio.Lock()
        self._last_temp_hist_call: float = 0.0

    def reset_clients(self) -> None:
        self._content_ctx = None
        self._quote_ctx = None

    async def _get_contexts(self) -> tuple[AsyncContentContext, AsyncQuoteContext]:
        if self._content_ctx is not None and self._quote_ctx is not None:
            return self._content_ctx, self._quote_ctx
        async with self._lock:
            if self._content_ctx is not None and self._quote_ctx is not None:
                return self._content_ctx, self._quote_ctx
            sdk_cfg, _ = await self.auth_service.build_http_sdk_config(
                allow_interactive_oauth=False
            )
            self._content_ctx = AsyncContentContext.create(sdk_cfg)
            self._quote_ctx = AsyncQuoteContext.create(sdk_cfg)
            return self._content_ctx, self._quote_ctx

    async def get_news(
        self,
        symbol: str,
        *,
        limit: int = 30,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        sym = symbol.upper().strip()
        Market.from_symbol(sym)
        now = time.monotonic()
        cached = self._news_cache.get(sym)
        if not force_refresh and cached is not None and (now - cached[0]) < self.ttl_seconds:
            return cached[1][:limit]

        cctx, _ = await self._get_contexts()
        raw_items = await cctx.news(sym)
        items = [_serialize_content_item(it, "news") for it in raw_items]
        items.sort(key=lambda x: x["published_at"], reverse=True)
        self._news_cache[sym] = (now, items)
        return items[:limit]

    async def get_topics(
        self,
        symbol: str,
        *,
        limit: int = 20,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        sym = symbol.upper().strip()
        Market.from_symbol(sym)
        now = time.monotonic()
        cached = self._topics_cache.get(sym)
        if not force_refresh and cached is not None and (now - cached[0]) < self.ttl_seconds:
            return cached[1][:limit]

        cctx, _ = await self._get_contexts()
        raw_items = await cctx.topics(sym)
        items = [_serialize_content_item(it, "topic") for it in raw_items]
        items.sort(key=lambda x: x["published_at"], reverse=True)
        self._topics_cache[sym] = (now, items)
        return items[:limit]

    async def get_market_temperatures(
        self,
        *,
        markets: tuple[Market, ...] = (Market.HK, Market.US, Market.CN),
        as_of: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, Any]]:
        if as_of:
            target_date = as_of.strip()[:10]
            out: dict[str, dict[str, Any]] = {}
            for m in markets:
                try:
                    hist = await self.get_market_temperature_history(
                        m,
                        days=1095,
                        force_refresh=force_refresh,
                    )
                except Exception:
                    continue
                picked: dict[str, Any] | None = None
                for rec in reversed(hist):
                    if str(rec.get("date", "")) <= target_date:
                        picked = rec
                        break
                if picked is not None:
                    temp_val = int(picked.get("temperature", 0) or 0)
                    out[m.value] = {
                        "market": m.value,
                        "temperature": temp_val,
                        "valuation": int(picked.get("valuation", 0) or 0),
                        "sentiment": int(picked.get("sentiment", 0) or 0),
                        "description": str(picked.get("description") or _temperature_fallback_desc(temp_val)),
                        "timestamp": f"{picked['date']}T00:00:00+00:00",
                    }
            return out

        now = time.monotonic()
        out = {}
        missing: list[Market] = []
        for m in markets:
            cached = self._temp_cache.get(m.value)
            if not force_refresh and cached is not None and (now - cached[0]) < self.ttl_seconds:
                out[m.value] = cached[1]
            else:
                missing.append(m)

        if missing:
            _, qctx = await self._get_contexts()
            for m in missing:
                try:
                    raw = await qctx.market_temperature(MARKET_TO_LB[m])
                    item = _serialize_market_temp(m, raw)
                    self._temp_cache[m.value] = (now, item)
                    out[m.value] = item
                except Exception:
                    pass
        return out

    async def get_market_temperature_history(
        self,
        market: Market,
        *,
        days: int = 1095,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch historical daily market temperature (up to 3 years, 15-min TTL)."""
        eff_days = max(30, min(int(days), 1200))
        cache_key = (market.value, eff_days)
        now = time.monotonic()
        cached = self._temp_hist_cache.get(cache_key)
        if not force_refresh and cached is not None and (now - cached[0]) < 900.0:
            return cached[1]

        async with self._temp_hist_lock:
            now = time.monotonic()
            cached = self._temp_hist_cache.get(cache_key)
            if not force_refresh and cached is not None and (now - cached[0]) < 900.0:
                return cached[1]

            # Longbridge history_market_temperature enforces a 1s rate limit (429002); pace calls gently
            elapsed = now - self._last_temp_hist_call
            if self._last_temp_hist_call > 0 and elapsed < 0.75:
                await asyncio.sleep(0.75 - elapsed)

            _, qctx = await self._get_contexts()
            end_d = date.today()
            start_d = end_d - timedelta(days=eff_days)
            self._last_temp_hist_call = time.monotonic()
            res = await qctx.history_market_temperature(MARKET_TO_LB[market], start_d, end_d)
            records = getattr(res, "records", []) or []

            by_date: dict[str, dict[str, Any]] = {}
            for rec in records:
                ts_iso = _to_utc_iso(getattr(rec, "timestamp", None))
                day_str = ts_iso[:10]
                by_date[day_str] = {
                    "date": day_str,
                    "temperature": int(getattr(rec, "temperature", 0) or 0),
                    "valuation": int(getattr(rec, "valuation", 0) or 0),
                    "sentiment": int(getattr(rec, "sentiment", 0) or 0),
                    "description": str(getattr(rec, "description", "") or ""),
                }
            ordered = [by_date[k] for k in sorted(by_date.keys())]
            self._temp_hist_cache[cache_key] = (time.monotonic(), ordered)
            return ordered

    async def get_symbol_intel(
        self,
        symbol: str,
        *,
        limit: int = 30,
        include_topics: bool = True,
        include_temps: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        sym = symbol.upper().strip()
        market = Market.from_symbol(sym)

        news_items = await self.get_news(sym, limit=limit, force_refresh=force_refresh)
        topics_items: list[dict[str, Any]] = []
        if include_topics:
            try:
                topics_items = await self.get_topics(sym, limit=min(limit, 25), force_refresh=force_refresh)
            except Exception:
                topics_items = []

        market_temps: dict[str, dict[str, Any]] = {}
        if include_temps:
            try:
                market_temps = await self.get_market_temperatures(force_refresh=force_refresh)
            except Exception:
                market_temps = {}

        return {
            "symbol": sym,
            "market": market.value,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "news_count": len(news_items),
            "topics_count": len(topics_items),
            "news": news_items,
            "topics": topics_items,
            "market_temperatures": market_temps,
        }
