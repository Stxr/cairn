"""Unified three-market watchlist (`universe.yaml`) service shared by Web, CLI, and Feishu Bot."""

from __future__ import annotations

import threading
from collections.abc import Sequence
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

    def add_symbols(
        self,
        items: Sequence[str | dict[str, Any]],
        *,
        session: TradeSessionFilter | None = None,
        tradeable: bool | None = None,
    ) -> dict[str, Any]:
        """Atomically add multiple symbols to `universe.yaml` in a single lock & disk write.

        Each item may be a symbol string (e.g. ``"NVDA.US"``) or a dict ``{"symbol": ..., "name": ...}``.
        Enforces identical normalization, catalog name resolution, and CN read-only invariants.
        """
        normalized: list[tuple[str, str]] = []
        seen_input: set[str] = set()
        for raw in items:
            if isinstance(raw, str):
                raw_sym, raw_name = raw, ""
            else:
                raw_sym = str(raw.get("symbol") or "")
                raw_name = str(raw.get("name") or "")
            sym = raw_sym.strip().upper()
            if not sym or sym in seen_input:
                continue
            seen_input.add(sym)
            normalized.append((sym, raw_name.strip()))

        if not normalized:
            raise ValueError("至少需要提供一个标的代码")

        added: list[dict[str, str]] = []
        already_exists: list[dict[str, str]] = []
        invalid: list[dict[str, str]] = []

        with self._lock:
            uni = self._load()
            dirty = False

            for sym, explicit_name in normalized:
                if "." not in sym:
                    invalid.append(
                        {
                            "symbol": sym,
                            "reason": f"标的代码格式无效 '{sym}'，需带市场后缀（如 700.HK / AAPL.US / 600519.SH）",
                        }
                    )
                    continue
                market = Market.from_symbol(sym)
                if market not in SUPPORTED_MARKETS:
                    invalid.append(
                        {
                            "symbol": sym,
                            "reason": f"暂不支持的市场类型 '{market.value}'（仅支持 HK / US / CN）",
                        }
                    )
                    continue

                resolved_name = self._resolve_name(sym, explicit_name=explicit_name)
                eff_tradeable = (
                    False if market == Market.CN else (True if tradeable is None else bool(tradeable))
                )

                grp = uni.markets.get(market)
                if grp is None:
                    grp = _default_market_group(market)
                    uni.markets[market] = grp

                existing = next((e for e in grp.symbols if e.symbol.strip().upper() == sym), None)
                if existing is not None:
                    if resolved_name and not existing.name:
                        existing.name = resolved_name
                        dirty = True
                    if session is not None and existing.session != session:
                        existing.session = session
                        dirty = True
                    if market == Market.CN and existing.tradeable:
                        existing.tradeable = False
                        dirty = True
                    already_exists.append(
                        {"symbol": sym, "name": existing.name, "market": market.value}
                    )
                    continue

                grp.symbols.append(
                    SymbolEntry(
                        symbol=sym,
                        name=resolved_name,
                        tradeable=eff_tradeable,
                        session=session,
                    )
                )
                dirty = True
                added.append({"symbol": sym, "name": resolved_name, "market": market.value})

            if dirty:
                save_universe(uni, self.universe_path)

            summary = self._serialize(uni)
            return {
                **summary,
                "action": "batch_add",
                "added_count": len(added),
                "already_exists_count": len(already_exists),
                "invalid_count": len(invalid),
                "added": added,
                "already_exists": already_exists,
                "invalid": invalid,
            }

    def remove_symbols(self, symbols: Sequence[str]) -> dict[str, Any]:
        """Atomically remove multiple symbols from `universe.yaml` in a single lock & disk write."""
        targets: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            sym = raw.strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                targets.append(sym)

        if not targets:
            raise ValueError("至少需要提供一个待移除的标的代码")

        target_set = set(targets)
        removed_map: dict[str, dict[str, str]] = {}

        with self._lock:
            uni = self._load()
            for mkt, grp in uni.markets.items():
                kept: list[SymbolEntry] = []
                for entry in grp.symbols:
                    sym = entry.symbol.strip().upper()
                    if sym in target_set:
                        removed_map[sym] = {
                            "symbol": sym,
                            "name": entry.name,
                            "market": mkt.value,
                        }
                    else:
                        kept.append(entry)
                grp.symbols = kept

            if removed_map:
                save_universe(uni, self.universe_path)

            summary = self._serialize(uni)
            removed = [removed_map[s] for s in targets if s in removed_map]
            not_found = [s for s in targets if s not in removed_map]
            return {
                **summary,
                "action": "batch_remove",
                "removed_count": len(removed),
                "not_found_count": len(not_found),
                "removed": removed,
                "not_found": not_found,
            }

    def clear_market(self, market: Market | None = None) -> dict[str, Any]:
        """Atomically clear one market (HK/US/CN) or all markets in `universe.yaml`."""
        if market is not None and market not in SUPPORTED_MARKETS:
            raise ValueError(f"暂不支持的市场类型 '{market.value}'（仅支持 HK / US / CN）")

        removed: list[dict[str, str]] = []
        with self._lock:
            uni = self._load()
            target_markets = (market,) if market is not None else SUPPORTED_MARKETS
            for mkt in target_markets:
                grp = uni.markets.get(mkt)
                if grp is None or not grp.symbols:
                    continue
                for entry in grp.symbols:
                    removed.append(
                        {
                            "symbol": entry.symbol.strip().upper(),
                            "name": entry.name,
                            "market": mkt.value,
                        }
                    )
                grp.symbols = []

            if removed:
                save_universe(uni, self.universe_path)

            summary = self._serialize(uni)
            return {
                **summary,
                "action": "clear",
                "market": market.value if market is not None else "ALL",
                "removed_count": len(removed),
                "removed": removed,
            }
