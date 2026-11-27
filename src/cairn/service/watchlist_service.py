"""Unified three-market watchlist (`universe.yaml`) service shared by Web, CLI, and Feishu Bot."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from cairn.core.config import (
    MarketGroupConfig,
    SymbolEntry,
    UniverseConfig,
    load_universe,
    save_universe,
)
from cairn.core.models import Market, TradeSessionFilter
from cairn.data.quota import StateDatabase

SUPPORTED_MARKETS: tuple[Market, ...] = (Market.HK, Market.US, Market.CN)


def _default_market_group(market: Market) -> MarketGroupConfig:
    return MarketGroupConfig(
        execution="signal_only" if market == Market.CN else "auto",
        session=TradeSessionFilter.INTRADAY,
        symbols=[],
    )


class WatchlistService:
    """Single source of truth for reading, adding, and removing symbols in `universe.yaml`.

    Shared equally across Web API, CLI (`cairn watchlist`), and Feishu Bot (`/watch`) so all
    three surfaces enforce identical normalization, CN read-only invariants, name resolution,
    and atomic YAML persistence.
    """

    def __init__(
        self,
        *,
        universe_path: Path,
        state_db: StateDatabase | None = None,
    ) -> None:
        self.universe_path = universe_path
        self.state_db = state_db
        self._lock = threading.Lock()

    def _load(self) -> UniverseConfig:
        if self.universe_path.exists():
            try:
                return load_universe(self.universe_path)
            except Exception:
                pass
        return UniverseConfig(
            markets={m: _default_market_group(m) for m in SUPPORTED_MARKETS}
        )

    def _resolve_name(self, symbol: str, explicit_name: str = "") -> str:
        clean = explicit_name.strip()
        if clean:
            return clean
        if self.state_db is None:
            return ""
        st = self.state_db.get_static(symbol)
        if st is not None:
            if st.name_cn and st.name_cn.strip():
                return st.name_cn.strip()
            if st.name_en and st.name_en.strip():
                return st.name_en.strip()
        try:
            hits = self.state_db.search_symbol_catalog(symbol, limit=5)
            for row in hits:
                if str(row.get("symbol", "")).upper() == symbol:
                    candidate = str(row.get("name_zh") or row.get("name_en") or "").strip()
                    if candidate:
                        return candidate
        except Exception:
            pass
        return ""

    def _serialize(self, uni: UniverseConfig, *, market: Market | None = None) -> dict[str, Any]:
        by_market: dict[str, int] = {m.value: 0 for m in SUPPORTED_MARKETS}
        items: list[dict[str, Any]] = []
        for mkt in SUPPORTED_MARKETS:
            grp = uni.markets.get(mkt)
            if grp is None:
                continue
            by_market[mkt.value] = len(grp.symbols)
            if market is not None and mkt != market:
                continue
            for entry in grp.symbols:
                sym = entry.symbol.strip().upper()
                sess = entry.session or grp.session
                is_cn = mkt == Market.CN
                items.append(
                    {
                        "symbol": sym,
                        "name": entry.name,
                        "market": mkt.value,
                        "session": sess.value,
                        "tradeable": False if is_cn else bool(entry.tradeable),
                        "cn_hard_locked": is_cn,
                    }
                )
        return {
            "universe_path": str(self.universe_path),
            "total_count": sum(by_market.values()),
            "by_market": by_market,
            "items": items,
        }

    def list_watchlist(self, *, market: Market | None = None) -> dict[str, Any]:
        with self._lock:
            uni = self._load()
            return self._serialize(uni, market=market)

    def add_symbol(
        self,
        symbol: str,
        *,
        name: str = "",
        session: TradeSessionFilter | None = None,
        tradeable: bool | None = None,
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not sym or "." not in sym:
            raise ValueError(f"标的代码格式无效 '{symbol}'，需带市场后缀（如 700.HK / AAPL.US / 600519.SH）")
        market = Market.from_symbol(sym)
        if market not in SUPPORTED_MARKETS:
            raise ValueError(f"暂不支持的市场类型 '{market.value}'（仅支持 HK / US / CN）")

        resolved_name = self._resolve_name(sym, explicit_name=name)
        eff_tradeable = False if market == Market.CN else (True if tradeable is None else bool(tradeable))

        with self._lock:
            uni = self._load()
            grp = uni.markets.get(market)
            if grp is None:
                grp = _default_market_group(market)
                uni.markets[market] = grp

            existing = next((e for e in grp.symbols if e.symbol.strip().upper() == sym), None)
            if existing is not None:
                updated = False
                if resolved_name and not existing.name:
                    existing.name = resolved_name
                    updated = True
                if session is not None and existing.session != session:
                    existing.session = session
                    updated = True
                if market == Market.CN and existing.tradeable:
                    existing.tradeable = False
                    updated = True
                if updated:
                    save_universe(uni, self.universe_path)
                summary = self._serialize(uni)
                return {
                    **summary,
                    "action": "add",
                    "symbol": sym,
                    "name": existing.name,
                    "market": market.value,
                    "added": False,
                    "already_exists": True,
                }

            new_entry = SymbolEntry(
                symbol=sym,
                name=resolved_name,
                tradeable=eff_tradeable,
                session=session,
            )
            grp.symbols.append(new_entry)
            save_universe(uni, self.universe_path)
            summary = self._serialize(uni)
            return {
                **summary,
                "action": "add",
                "symbol": sym,
                "name": resolved_name,
                "market": market.value,
                "added": True,
                "already_exists": False,
            }

    def remove_symbol(self, symbol: str) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("标的代码不能为空")
        market = Market.from_symbol(sym)

        with self._lock:
            uni = self._load()
            removed = False
            removed_name = ""
            removed_market = market.value
            for mkt, grp in uni.markets.items():
                kept: list[SymbolEntry] = []
                for entry in grp.symbols:
                    if entry.symbol.strip().upper() == sym:
                        removed = True
                        removed_name = entry.name
                        removed_market = mkt.value
                    else:
                        kept.append(entry)
                grp.symbols = kept

            if removed:
                save_universe(uni, self.universe_path)

            summary = self._serialize(uni)
            return {
                **summary,
                "action": "remove",
                "symbol": sym,
                "name": removed_name,
                "market": removed_market,
                "removed": removed,
            }
