"""SQLite WAL state store, monthly free-quota ledger, and dual sliding-window rate limiters."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cairn.core.models import CorpAction, SecurityStatic, Signal

BEIJING_TZ = ZoneInfo("Asia/Shanghai")


class QuotaBudgetExceededError(RuntimeError):
    """Raised when querying a new symbol would exceed the configured monthly budget."""


class StateDatabase:
    """SQLite (WAL mode) metadata store for quota ledger, sync watermarks, static info, and logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monthly_symbol_quota (
                    month TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    query_count INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (month, symbol)
                );

                CREATE TABLE IF NOT EXISTS sync_coverage (
                    symbol TEXT NOT NULL,
                    period TEXT NOT NULL,
                    session TEXT NOT NULL,
                    earliest_ts TEXT,
                    latest_ts TEXT,
                    bar_count INTEGER NOT NULL DEFAULT 0,
                    history_floor_date TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (symbol, period, session)
                );

                CREATE TABLE IF NOT EXISTS security_static (
                    symbol TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    name_zh TEXT NOT NULL DEFAULT '',
                    name_en TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'HKD',
                    lot_size INTEGER NOT NULL DEFAULT 1,
                    exchange TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS corp_actions (
                    symbol TEXT NOT NULL,
                    ex_date TEXT NOT NULL,
                    cash_dividend REAL NOT NULL DEFAULT 0.0,
                    split_ratio REAL NOT NULL DEFAULT 1.0,
                    source TEXT NOT NULL DEFAULT 'longbridge',
                    PRIMARY KEY (symbol, ex_date)
                );

                CREATE TABLE IF NOT EXISTS signals_log (
                    signal_id TEXT PRIMARY KEY,
                    strategy TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    market TEXT NOT NULL,
                    period TEXT NOT NULL,
                    side TEXT NOT NULL,
                    price REAL NOT NULL,
                    reason TEXT NOT NULL,
                    indicators_json TEXT NOT NULL DEFAULT '{}',
                    bar_ts TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders_log (
                    client_request_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    mode TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    market TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    price REAL,
                    order_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS symbol_catalog (
                    symbol TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    market TEXT NOT NULL,
                    name_zh TEXT NOT NULL DEFAULT '',
                    name_en TEXT NOT NULL DEFAULT '',
                    pinyin TEXT NOT NULL DEFAULT '',
                    asset_type TEXT NOT NULL DEFAULT 'STOCK',
                    source TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_symbol_catalog_market
                    ON symbol_catalog(market);
                CREATE INDEX IF NOT EXISTS idx_symbol_catalog_code
                    ON symbol_catalog(code);

                CREATE TABLE IF NOT EXISTS ai_analyses (
                    analysis_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    market TEXT NOT NULL,
                    period TEXT NOT NULL,
                    session TEXT NOT NULL DEFAULT 'intraday',
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    thinking_level TEXT NOT NULL DEFAULT 'medium',
                    verdict TEXT NOT NULL,
                    verdict_label TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    sentiment_score REAL NOT NULL DEFAULT 0.0,
                    headline TEXT NOT NULL DEFAULT '',
                    base_price REAL,
                    base_bar_ts TEXT,
                    support_level REAL,
                    resistance_level REAL,
                    recommended_strategy TEXT NOT NULL DEFAULT '',
                    backtest_top_strategy TEXT NOT NULL DEFAULT '',
                    backtest_best_return_pct REAL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_favorites (
                    scope TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (scope, item_id)
                );

                CREATE INDEX IF NOT EXISTS idx_user_favorites_scope_order
                    ON user_favorites(scope, sort_order ASC, created_at ASC);

                CREATE INDEX IF NOT EXISTS idx_ai_analyses_symbol_created
                    ON ai_analyses(symbol, created_at DESC);

                CREATE TABLE IF NOT EXISTS monitor_strategies (
                    name TEXT PRIMARY KEY,
                    strategy_type TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    period TEXT NOT NULL DEFAULT '1m',
                    symbols_json TEXT NOT NULL DEFAULT '[]',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    channels_json TEXT NOT NULL DEFAULT '[]',
                    buy_only INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_prefs (
                    channel_key TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS feishu_targets (
                    receive_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    receive_id_type TEXT NOT NULL DEFAULT 'auto',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    strategies_json TEXT NOT NULL DEFAULT '[]',
                    receive_all INTEGER NOT NULL DEFAULT 0,
                    receive_ops_alerts INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS provider_daily_quota (
                    provider TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    day_cst TEXT NOT NULL,
                    call_count INTEGER NOT NULL DEFAULT 0,
                    last_called_at TEXT NOT NULL,
                    PRIMARY KEY (provider, tool_name, day_cst)
                );

                CREATE TABLE IF NOT EXISTS paper_positions (
                    strategy TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    market TEXT NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    quantity INTEGER NOT NULL DEFAULT 0,
                    avg_cost REAL NOT NULL DEFAULT 0.0,
                    entry_ts TEXT,
                    last_price REAL NOT NULL DEFAULT 0.0,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    total_fees REAL NOT NULL DEFAULT 0.0,
                    wins INTEGER NOT NULL DEFAULT 0,
                    losses INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (strategy, symbol)
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    trade_id TEXT PRIMARY KEY,
                    strategy TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    market TEXT NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    fill_price REAL NOT NULL,
                    fees REAL NOT NULL DEFAULT 0.0,
                    realized_pnl REAL,
                    return_pct REAL,
                    broker_order_id TEXT,
                    broker_status TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    executed_at TEXT NOT NULL
                );
                """
            )

    # --- Daily Per-Provider Tool Quota Ledger (Asia/Shanghai calendar day) ---

    @staticmethod
    def current_beijing_day(now: datetime | None = None) -> str:
        dt = now or datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d")

    def get_provider_daily_quota(
        self,
        provider: str,
        *,
        day_cst: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return `{tool_name: {used, last_called_at}}` for the given Beijing calendar day."""
        day_key = day_cst or self.current_beijing_day()
        prov = provider.strip().lower()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT tool_name, call_count, last_called_at
                FROM provider_daily_quota
                WHERE provider = ? AND day_cst = ?
                ORDER BY tool_name ASC
                """,
                (prov, day_key),
            ).fetchall()
        return {
            str(r["tool_name"]): {
                "used": int(r["call_count"]),
                "last_called_at": str(r["last_called_at"]),
            }
            for r in rows
        }

    def record_provider_tool_call(
        self,
        provider: str,
        tool_name: str,
        *,
        budget: int,
        day_cst: str | None = None,
    ) -> int:
        """Reserve and record one daily tool call; raises `QuotaBudgetExceededError` if at budget."""
        day_key = day_cst or self.current_beijing_day()
        prov = provider.strip().lower()
        tool = tool_name.strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT call_count
                FROM provider_daily_quota
                WHERE provider = ? AND tool_name = ? AND day_cst = ?
                """,
                (prov, tool, day_key),
            ).fetchone()
            used = int(row["call_count"]) if row else 0
            if budget > 0 and used >= budget:
                raise QuotaBudgetExceededError(
                    f"Provider '{prov}' tool '{tool}' reached daily budget ({used}/{budget}) "
                    f"for Beijing date {day_key}."
                )
            next_count = used + 1
            conn.execute(
                """
                INSERT INTO provider_daily_quota (provider, tool_name, day_cst, call_count, last_called_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(provider, tool_name, day_cst) DO UPDATE SET
                    call_count = call_count + 1,
                    last_called_at = excluded.last_called_at
                """,
                (prov, tool, day_key, now_iso),
            )
            return next_count

    # --- Quota Ledger ---

    @staticmethod
    def current_month_key(now: datetime | None = None) -> str:
        dt = now or datetime.now(timezone.utc)
        return dt.strftime("%Y-%m")

    def get_month_symbols(self, month: str | None = None) -> list[dict[str, Any]]:
        m = month or self.current_month_key()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT month, symbol, first_seen_at, last_seen_at, query_count
                FROM monthly_symbol_quota
                WHERE month = ?
                ORDER BY first_seen_at ASC
                """,
                (m,),
            ).fetchall()
        return [dict(r) for r in rows]

    def has_queried_symbol_this_month(self, symbol: str, month: str | None = None) -> bool:
        m = month or self.current_month_key()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM monthly_symbol_quota WHERE month = ? AND symbol = ?",
                (m, symbol.upper()),
            ).fetchone()
        return row is not None

    def record_symbol_query(
        self,
        symbol: str,
        budget: int,
        month: str | None = None,
    ) -> bool:
        """Record a symbol query for the calendar month.

        Returns True if this consumed a NEW unique symbol slot, False if already counted.
        Raises QuotaBudgetExceededError before consuming if budget would be exceeded.
        """
        m = month or self.current_month_key()
        sym = symbol.upper()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT query_count FROM monthly_symbol_quota WHERE month = ? AND symbol = ?",
                (m, sym),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE monthly_symbol_quota
                    SET last_seen_at = ?, query_count = query_count + 1
                    WHERE month = ? AND symbol = ?
                    """,
                    (now_iso, m, sym),
                )
                return False

            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM monthly_symbol_quota WHERE month = ?",
                (m,),
            ).fetchone()
            used = int(count_row["cnt"]) if count_row else 0
            if used >= budget:
                raise QuotaBudgetExceededError(
                    f"Monthly unique symbol budget reached ({used}/{budget}) for {m}; "
                    f"refusing to query new symbol {sym}. "
                    f"Raise CAIRN_MONTHLY_QUOTA_BUDGET or wait for next calendar month."
                )

            conn.execute(
                """
                INSERT INTO monthly_symbol_quota (month, symbol, first_seen_at, last_seen_at, query_count)
                VALUES (?, ?, ?, ?, 1)
                """,
                (m, sym, now_iso, now_iso),
            )
            return True

    def seed_month_symbols(self, symbols: list[str], month: str | None = None) -> int:
        """Seed already-queried symbols (e.g. from external CLI checks) into ledger."""
        m = month or self.current_month_key()
        now_iso = datetime.now(timezone.utc).isoformat()
        added = 0
        with self._connect() as conn:
            for s in symbols:
                sym = s.upper()
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO monthly_symbol_quota
                        (month, symbol, first_seen_at, last_seen_at, query_count)
                    VALUES (?, ?, ?, ?, 1)
                    """,
                    (m, sym, now_iso, now_iso),
                )
                if cur.rowcount > 0:
                    added += 1
        return added

    # --- Sync Coverage (Cache Watermarks) ---

    def get_sync_coverage(
        self, symbol: str, period: str, session: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT symbol, period, session, earliest_ts, latest_ts,
                       bar_count, history_floor_date, updated_at
                FROM sync_coverage
                WHERE symbol = ? AND period = ? AND session = ?
                """,
                (symbol.upper(), period, session),
            ).fetchone()
        return dict(row) if row else None

    def upsert_sync_coverage(
        self,
        symbol: str,
        period: str,
        session: str,
        earliest_ts: datetime | None,
        latest_ts: datetime | None,
        bar_count: int,
        history_floor_date: str | None = None,
    ) -> None:
        sym = symbol.upper()
        existing = self.get_sync_coverage(sym, period, session)
        floor = history_floor_date or (existing["history_floor_date"] if existing else None)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_coverage
                    (symbol, period, session, earliest_ts, latest_ts, bar_count, history_floor_date, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, period, session) DO UPDATE SET
                    earliest_ts = excluded.earliest_ts,
                    latest_ts = excluded.latest_ts,
                    bar_count = excluded.bar_count,
                    history_floor_date = COALESCE(excluded.history_floor_date, sync_coverage.history_floor_date),
                    updated_at = excluded.updated_at
                """,
                (
                    sym,
                    period,
                    session,
                    earliest_ts.isoformat() if earliest_ts else None,
                    latest_ts.isoformat() if latest_ts else None,
                    bar_count,
                    floor,
                    now_iso,
                ),
            )

    def list_sync_coverage(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, period, session, earliest_ts, latest_ts,
                       bar_count, history_floor_date, updated_at
                FROM sync_coverage
                ORDER BY symbol ASC, period ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Security Static Info ---

    def upsert_static(self, info: SecurityStatic) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO security_static
                    (symbol, market, name_zh, name_en, currency, lot_size, exchange, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    market = excluded.market,
                    name_zh = excluded.name_zh,
                    name_en = excluded.name_en,
                    currency = excluded.currency,
                    lot_size = excluded.lot_size,
                    exchange = excluded.exchange,
                    updated_at = excluded.updated_at
                """,
                (
                    info.symbol.upper(),
                    info.market.value,
                    info.name_zh,
                    info.name_en,
                    info.currency,
                    info.lot_size,
                    info.exchange,
                    info.updated_at.isoformat(),
                ),
            )

    def get_static(self, symbol: str) -> SecurityStatic | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM security_static WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
        if not row:
            return None
        return SecurityStatic(
            symbol=row["symbol"],
            market=row["market"],
            name_zh=row["name_zh"],
            name_en=row["name_en"],
            currency=row["currency"],
            lot_size=int(row["lot_size"]),
            exchange=row["exchange"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def list_all_statics(self) -> list[SecurityStatic]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM security_static ORDER BY symbol ASC"
            ).fetchall()
        return [
            SecurityStatic(
                symbol=row["symbol"],
                market=row["market"],
                name_zh=row["name_zh"],
                name_en=row["name_en"],
                currency=row["currency"],
                lot_size=int(row["lot_size"]),
                exchange=row["exchange"],
                updated_at=datetime.fromisoformat(row["updated_at"]),
            )
            for row in rows
        ]

    # --- Symbol Directory Catalog (CN / HK / US Search & Autocomplete) ---

    def upsert_catalog_entries(self, entries: list[dict[str, Any]]) -> int:
        """Bulk upsert security directory rows while preserving non-empty zh/en/pinyin fields."""
        if not entries:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        rows: list[tuple[str, str, str, str, str, str, str, str, str]] = []
        for item in entries:
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym or "." not in sym:
                continue
            code = str(item.get("code") or sym.split(".", 1)[0]).strip().upper()
            market = str(item.get("market") or "").strip().upper()
            if not market:
                continue
            rows.append(
                (
                    sym,
                    code,
                    market,
                    str(item.get("name_zh") or "").strip(),
                    str(item.get("name_en") or "").strip(),
                    str(item.get("pinyin") or "").strip().upper(),
                    str(item.get("asset_type") or "STOCK").strip().upper(),
                    str(item.get("source") or "").strip(),
                    str(item.get("updated_at") or now_iso),
                )
            )
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO symbol_catalog
                    (symbol, code, market, name_zh, name_en, pinyin, asset_type, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    code = excluded.code,
                    market = excluded.market,
                    name_zh = CASE WHEN excluded.name_zh != '' THEN excluded.name_zh ELSE symbol_catalog.name_zh END,
                    name_en = CASE WHEN excluded.name_en != '' THEN excluded.name_en ELSE symbol_catalog.name_en END,
                    pinyin = CASE WHEN excluded.pinyin != '' THEN excluded.pinyin ELSE symbol_catalog.pinyin END,
                    asset_type = CASE WHEN excluded.asset_type != '' THEN excluded.asset_type ELSE symbol_catalog.asset_type END,
                    source = CASE WHEN excluded.source != '' THEN excluded.source ELSE symbol_catalog.source END,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def get_catalog_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT market, COUNT(*) AS cnt, MAX(updated_at) AS latest
                FROM symbol_catalog
                GROUP BY market
                """
            ).fetchall()
        by_market: dict[str, int] = {}
        total = 0
        latest: str | None = None
        for r in rows:
            mkt = str(r["market"])
            cnt = int(r["cnt"])
            by_market[mkt] = cnt
            total += cnt
            ts = r["latest"]
            if ts and (latest is None or str(ts) > latest):
                latest = str(ts)
        return {
            "total": total,
            "by_market": by_market,
            "updated_at": latest,
        }

    def lookup_catalog_names(self, symbols: list[str]) -> dict[str, str]:
        """Resolve display names for a specific list of symbols from symbol_catalog."""
        clean = [s.strip().upper() for s in symbols if s and s.strip()]
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT symbol, name_zh, name_en
                FROM symbol_catalog
                WHERE symbol IN ({placeholders})
                """,
                clean,
            ).fetchall()
        out: dict[str, str] = {}
        for r in rows:
            name = (r["name_zh"] or r["name_en"] or "").strip()
            if name:
                out[str(r["symbol"]).upper()] = name
        return out

    def resolve_symbol_name(self, symbol: str) -> str:
        """Resolve canonical display name for a single symbol (catalog preferred, static fallback)."""
        sym = symbol.strip().upper()
        if not sym:
            return ""
        names = self.lookup_catalog_names([sym])
        if names.get(sym):
            return names[sym]
        st = self.get_static(sym)
        if st and (st.name_zh or st.name_en):
            return (st.name_zh or st.name_en).strip()
        return ""

    def search_symbol_catalog(
        self,
        query: str,
        *,
        market: str | None = None,
        limit: int = 20,
        offset: int = 0,
        exclude_symbols: set[str] | tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Search or browse cached CN/HK/US symbols with deterministic offset pagination."""
        q = query.strip()
        eff_limit = max(1, min(limit, 200))
        eff_offset = max(0, int(offset))

        where_parts: list[str] = []
        params: list[Any] = []

        if q:
            q_upper = q.upper()
            q_like = f"%{q}%"
            q_upper_like = f"%{q_upper}%"
            q_prefix = f"{q}%"
            q_upper_prefix = f"{q_upper}%"
            # For HK numeric queries like "00700" also match stripped code "700"
            q_stripped = q_upper.lstrip("0") or q_upper
            where_parts.append(
                "(symbol LIKE ? OR code LIKE ? OR code = ? OR name_zh LIKE ? OR UPPER(name_en) LIKE ? OR pinyin LIKE ?)"
            )
            params.extend([q_upper_like, q_upper_like, q_stripped, q_like, q_upper_like, q_upper_like])

        if market and market.upper() in ("CN", "HK", "US"):
            where_parts.append("market = ?")
            params.append(market.upper())

        excl_list = sorted({s.upper() for s in (exclude_symbols or ()) if s})
        # SQLite handles thousands of bound params easily; guard only extreme sizes
        if excl_list and len(excl_list) <= 900:
            placeholders = ",".join("?" for _ in excl_list)
            where_parts.append(f"symbol NOT IN ({placeholders})")
            params.extend(excl_list)
            post_exclude: set[str] = set()
        else:
            post_exclude = set(excl_list)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        if q:
            sql = f"""
                SELECT symbol, code, market, name_zh, name_en, pinyin, asset_type, source
                FROM symbol_catalog
                {where_sql}
                ORDER BY
                    CASE
                        WHEN symbol = ? OR code = ? OR code = ? OR name_zh = ? THEN 0
                        WHEN pinyin = ? THEN 1
                        WHEN code LIKE ? OR symbol LIKE ? OR name_zh LIKE ? OR pinyin LIKE ? THEN 2
                        WHEN UPPER(name_en) LIKE ? THEN 3
                        ELSE 4
                    END ASC,
                    CASE asset_type
                        WHEN 'STOCK' THEN 0
                        WHEN 'ETF' THEN 1
                        WHEN 'INDEX' THEN 2
                        ELSE 3
                    END ASC,
                    LENGTH(symbol) ASC,
                    symbol ASC
                LIMIT ? OFFSET ?
            """
            params.extend(
                [
                    q_upper,
                    q_upper,
                    q_stripped,
                    q,
                    q_upper,
                    q_upper_prefix,
                    q_upper_prefix,
                    q_prefix,
                    q_upper_prefix,
                    q_upper_prefix,
                    eff_limit,
                    eff_offset,
                ]
            )
        else:
            sql = f"""
                SELECT symbol, code, market, name_zh, name_en, pinyin, asset_type, source
                FROM symbol_catalog
                {where_sql}
                ORDER BY
                    CASE asset_type
                        WHEN 'INDEX' THEN 0
                        WHEN 'STOCK' THEN 1
                        WHEN 'ETF' THEN 2
                        ELSE 3
                    END ASC,
                    symbol ASC
                LIMIT ? OFFSET ?
            """
            params.extend([eff_limit, eff_offset])

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            sym = str(r["symbol"])
            if post_exclude and sym.upper() in post_exclude:
                continue
            out.append(
                {
                    "symbol": sym,
                    "code": str(r["code"]),
                    "market": str(r["market"]),
                    "name": (str(r["name_zh"]) or str(r["name_en"])).strip(),
                    "name_zh": str(r["name_zh"]),
                    "name_en": str(r["name_en"]),
                    "pinyin": str(r["pinyin"]),
                    "asset_type": str(r["asset_type"]),
                    "source": str(r["source"]),
                }
            )
        return out

    # --- Corporate Actions ---

    def upsert_corp_actions(self, actions: list[CorpAction]) -> int:
        if not actions:
            return 0
        with self._connect() as conn:
            for a in actions:
                conn.execute(
                    """
                    INSERT INTO corp_actions (symbol, ex_date, cash_dividend, split_ratio, source)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, ex_date) DO UPDATE SET
                        cash_dividend = excluded.cash_dividend,
                        split_ratio = excluded.split_ratio,
                        source = excluded.source
                    """,
                    (a.symbol.upper(), a.ex_date, a.cash_dividend, a.split_ratio, a.source),
                )
        return len(actions)

    def delete_corp_actions_by_source(
        self,
        symbol: str,
        source: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        """Delete `corp_actions` rows for `symbol` matching `source` (optionally bounded by ISO ex_date)."""
        clauses = ["symbol = ?", "source = ?"]
        params: list[Any] = [symbol.upper(), source]
        if start_date is not None:
            clauses.append("ex_date >= ?")
            params.append(start_date)
        if end_date is not None:
            clauses.append("ex_date <= ?")
            params.append(end_date)
        with self._connect() as conn:
            cur = conn.execute(
                f"DELETE FROM corp_actions WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(cur.rowcount or 0)

    def get_corp_actions(self, symbol: str) -> list[CorpAction]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, ex_date, cash_dividend, split_ratio, source
                FROM corp_actions
                WHERE symbol = ?
                ORDER BY ex_date ASC
                """,
                (symbol.upper(),),
            ).fetchall()
        return [
            CorpAction(
                symbol=r["symbol"],
                ex_date=r["ex_date"],
                cash_dividend=float(r["cash_dividend"]),
                split_ratio=float(r["split_ratio"]),
                source=r["source"],
            )
            for r in rows
        ]

    # --- Signal & Order Audit Logs ---

    def log_signal(self, signal: Signal) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO signals_log
                    (signal_id, strategy, symbol, market, period, side, price, reason, indicators_json, bar_ts, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.signal_id,
                    signal.strategy,
                    signal.symbol.upper(),
                    signal.market.value,
                    signal.period.value,
                    signal.side.value,
                    signal.price,
                    signal.reason,
                    json.dumps(signal.indicators, ensure_ascii=False),
                    signal.timestamp.isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def log_order(
        self,
        client_request_id: str,
        order_id: str | None,
        mode: str,
        symbol: str,
        market: str,
        side: str,
        quantity: int,
        price: float | None,
        order_type: str,
        status: str,
        message: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO orders_log
                    (client_request_id, order_id, mode, symbol, market, side, quantity, price, order_type, status, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_request_id) DO UPDATE SET
                    order_id = COALESCE(excluded.order_id, orders_log.order_id),
                    status = excluded.status,
                    message = excluded.message
                """,
                (
                    client_request_id,
                    order_id,
                    mode,
                    symbol.upper(),
                    market,
                    side,
                    quantity,
                    price,
                    order_type,
                    status,
                    message,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_signals(
        self,
        *,
        limit: int = 200,
        symbol: str | None = None,
        strategy: str | None = None,
        market: str | None = None,
        side: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if market:
            clauses.append("market = ?")
            params.append(market.upper())
        if side:
            clauses.append("side = ?")
            params.append(side.upper())
        params.append(max(1, min(limit, 1000)))

        sql = f"""
            SELECT signal_id, strategy, symbol, market, period, side, price,
                   reason, indicators_json, bar_ts, created_at
            FROM signals_log
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["indicators"] = json.loads(item.pop("indicators_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["indicators"] = {}
            out.append(item)
        return out

    def list_orders(
        self,
        *,
        limit: int = 200,
        symbol: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        if status:
            clauses.append("status = ?")
            params.append(status)
        params.append(max(1, min(limit, 1000)))

        sql = f"""
            SELECT client_request_id, order_id, mode, symbol, market, side,
                   quantity, price, order_type, status, message, created_at
            FROM orders_log
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_signal_summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM signals_log").fetchone()[0])
            by_market = {
                r["market"]: int(r["cnt"])
                for r in conn.execute(
                    "SELECT market, COUNT(*) AS cnt FROM signals_log GROUP BY market"
                ).fetchall()
            }
            by_side = {
                r["side"]: int(r["cnt"])
                for r in conn.execute(
                    "SELECT side, COUNT(*) AS cnt FROM signals_log GROUP BY side"
                ).fetchall()
            }
            latest_row = conn.execute(
                "SELECT created_at FROM signals_log ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            orders_total = int(conn.execute("SELECT COUNT(*) FROM orders_log").fetchone()[0])
        return {
            "total_signals": total,
            "total_orders": orders_total,
            "by_market": by_market,
            "by_side": by_side,
            "latest_signal_at": latest_row["created_at"] if latest_row else None,
        }

    # --- AI Research Analysis Audit & Accuracy Tracking ---

    def log_ai_analysis(self, record: dict[str, Any]) -> str:
        """Persist an AI research analysis snapshot for forward accuracy evaluation."""
        analysis_id = str(record["analysis_id"])
        created_at = str(record.get("created_at") or datetime.now(timezone.utc).isoformat())
        payload_json = json.dumps(record.get("payload") or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ai_analyses (
                    analysis_id, symbol, market, period, session,
                    provider, model, thinking_level,
                    verdict, verdict_label, confidence, sentiment_score, headline,
                    base_price, base_bar_ts, support_level, resistance_level,
                    recommended_strategy, backtest_top_strategy, backtest_best_return_pct,
                    payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    analysis_id,
                    str(record["symbol"]).upper(),
                    str(record.get("market") or "UNKNOWN").upper(),
                    str(record.get("period") or "5m"),
                    str(record.get("session") or "intraday"),
                    str(record.get("provider") or ""),
                    str(record.get("model") or ""),
                    str(record.get("thinking_level") or ""),
                    str(record.get("verdict") or "NEUTRAL").upper(),
                    str(record.get("verdict_label") or ""),
                    float(record.get("confidence", 0.5) or 0.5),
                    float(record.get("sentiment_score", 0.0) or 0.0),
                    str(record.get("headline") or ""),
                    record.get("base_price"),
                    record.get("base_bar_ts"),
                    record.get("support_level"),
                    record.get("resistance_level"),
                    str(record.get("recommended_strategy") or ""),
                    str(record.get("backtest_top_strategy") or ""),
                    record.get("backtest_best_return_pct"),
                    payload_json,
                    created_at,
                ),
            )
        return analysis_id

    def list_ai_analyses(
        self,
        *,
        symbol: str | None = None,
        period: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper().strip())
        if period:
            clauses.append("period = ?")
            params.append(period.strip())
        params.append(max(1, min(limit, 500)))

        sql = f"""
            SELECT analysis_id, symbol, market, period, session,
                   provider, model, thinking_level,
                   verdict, verdict_label, confidence, sentiment_score, headline,
                   base_price, base_bar_ts, support_level, resistance_level,
                   recommended_strategy, backtest_top_strategy, backtest_best_return_pct,
                   payload_json, created_at
            FROM ai_analyses
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["payload"] = {}
            out.append(item)
        return out

    # --- User Favorites (persisted in cairn_state.sqlite & included in Google Drive WAL hot backup) ---

    def list_favorites(self, scope: str = "global_markets") -> list[str]:
        eff_scope = scope.strip() or "global_markets"
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT item_id
                FROM user_favorites
                WHERE scope = ?
                ORDER BY sort_order ASC, created_at ASC
                """,
                (eff_scope,),
            ).fetchall()
        return [str(r["item_id"]) for r in rows]

    def set_favorites(self, item_ids: list[str], scope: str = "global_markets") -> list[str]:
        eff_scope = scope.strip() or "global_markets"
        deduped: list[str] = []
        seen: set[str] = set()
        for raw in item_ids:
            cleaned = str(raw).strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            deduped.append(cleaned)

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM user_favorites WHERE scope = ?", (eff_scope,))
            if deduped:
                conn.executemany(
                    """
                    INSERT INTO user_favorites (scope, item_id, sort_order, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(eff_scope, item_id, idx, now) for idx, item_id in enumerate(deduped)],
                )
        return deduped

    # --- Dynamic Monitor Strategies (SQLite CRUD, migrated from strategies.yaml) ---

    @staticmethod
    def _row_to_monitor_strategy(row: sqlite3.Row) -> dict[str, Any]:
        try:
            symbols = json.loads(row["symbols_json"] or "[]")
        except json.JSONDecodeError:
            symbols = []
        try:
            params = json.loads(row["params_json"] or "{}")
        except json.JSONDecodeError:
            params = {}
        try:
            channels = json.loads(row["channels_json"] or "[]")
        except json.JSONDecodeError:
            channels = []
        return {
            "name": row["name"],
            "type": row["strategy_type"],
            "enabled": bool(row["enabled"]),
            "period": row["period"],
            "symbols": [str(s).strip().upper() for s in symbols if str(s).strip()],
            "params": params if isinstance(params, dict) else {},
            "channels": [str(c).strip().lower() for c in channels if str(c).strip()],
            "buy_only": bool(row["buy_only"]),
            "updated_at": row["updated_at"],
        }

    def list_monitor_strategies(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT name, strategy_type, enabled, period, symbols_json,
                       params_json, channels_json, buy_only, updated_at
                FROM monitor_strategies
                ORDER BY CASE WHEN period = 'day' THEN 0 ELSE 1 END, name ASC
                """
            ).fetchall()
        return [self._row_to_monitor_strategy(r) for r in rows]

    def get_monitor_strategy(self, name: str) -> dict[str, Any] | None:
        clean = name.strip()
        if not clean:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT name, strategy_type, enabled, period, symbols_json,
                       params_json, channels_json, buy_only, updated_at
                FROM monitor_strategies
                WHERE name = ?
                """,
                (clean,),
            ).fetchone()
        return self._row_to_monitor_strategy(row) if row is not None else None

    def upsert_monitor_strategy(
        self,
        *,
        name: str,
        strategy_type: str,
        enabled: bool = True,
        period: str = "1m",
        symbols: list[str] | None = None,
        params: dict[str, Any] | None = None,
        channels: list[str] | None = None,
        buy_only: bool = False,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        clean_type = strategy_type.strip().lower()
        if not clean_name:
            raise ValueError("策略名称不能为空")
        if not clean_type:
            raise ValueError("策略类型不能为空")
        norm_syms = list(dict.fromkeys(str(s).strip().upper() for s in (symbols or []) if str(s).strip()))
        norm_ch = list(dict.fromkeys(str(c).strip().lower() for c in (channels or []) if str(c).strip()))
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO monitor_strategies
                    (name, strategy_type, enabled, period, symbols_json, params_json, channels_json, buy_only, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    strategy_type = excluded.strategy_type,
                    enabled = excluded.enabled,
                    period = excluded.period,
                    symbols_json = excluded.symbols_json,
                    params_json = excluded.params_json,
                    channels_json = excluded.channels_json,
                    buy_only = excluded.buy_only,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_name,
                    clean_type,
                    1 if enabled else 0,
                    str(period).strip().lower() or "1m",
                    json.dumps(norm_syms, ensure_ascii=False),
                    json.dumps(params or {}, ensure_ascii=False),
                    json.dumps(norm_ch, ensure_ascii=False),
                    1 if buy_only else 0,
                    now_iso,
                ),
            )
        return self.get_monitor_strategy(clean_name) or {}

    def delete_monitor_strategy(self, name: str) -> bool:
        clean = name.strip()
        if not clean:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM monitor_strategies WHERE name = ?", (clean,))
            return int(cur.rowcount or 0) > 0

    def seed_monitor_strategies_if_empty(self, entries: list[dict[str, Any]]) -> int:
        """One-time migration from `strategies.yaml` when the SQLite table is empty."""
        if not entries:
            return 0
        with self._connect() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM monitor_strategies").fetchone()[0])
            if cnt > 0:
                return 0
        added = 0
        for e in entries:
            self.upsert_monitor_strategy(
                name=str(e["name"]),
                strategy_type=str(e["type"]),
                enabled=bool(e.get("enabled", True)),
                period=str(e.get("period", "1m")),
                symbols=list(e.get("symbols") or []),
                params=dict(e.get("params") or {}),
                channels=list(e.get("channels") or []),
                buy_only=bool(e.get("buy_only", False)),
            )
            added += 1
        return added

    # --- Global Notification Channel Preferences (SQLite) ---

    def get_channel_prefs(self) -> dict[str, bool]:
        with self._connect() as conn:
            rows = conn.execute("SELECT channel_key, enabled FROM channel_prefs").fetchall()
        return {str(r["channel_key"]).lower(): bool(r["enabled"]) for r in rows}

    def set_channel_enabled(self, channel_key: str, enabled: bool) -> dict[str, bool]:
        key = channel_key.strip().lower()
        if key not in ("feishu", "weixin", "macos", "console"):
            raise ValueError(f"不支持的通知渠道 '{channel_key}'，可选: feishu | weixin | macos | console")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_prefs (channel_key, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel_key) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (key, 1 if enabled else 0, now_iso),
            )
        return self.get_channel_prefs()

    # --- Feishu Multi-Group / Per-Target Strategy Routing (SQLite) ---

    @staticmethod
    def _row_to_feishu_target(row: sqlite3.Row) -> dict[str, Any]:
        try:
            strategies = json.loads(row["strategies_json"] or "[]")
        except json.JSONDecodeError:
            strategies = []
        norm_strats = list(
            dict.fromkeys(str(s).strip() for s in strategies if str(s).strip())
        )
        return {
            "receive_id": str(row["receive_id"]).strip(),
            "name": str(row["name"] or "").strip(),
            "receive_id_type": str(row["receive_id_type"] or "auto").strip().lower() or "auto",
            "enabled": bool(row["enabled"]),
            "strategies": norm_strats,
            "receive_all": bool(row["receive_all"]),
            "receive_ops_alerts": bool(row["receive_ops_alerts"]),
            "updated_at": row["updated_at"],
        }

    def list_feishu_targets(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receive_id, name, receive_id_type, enabled,
                       strategies_json, receive_all, receive_ops_alerts, updated_at
                FROM feishu_targets
                ORDER BY receive_all DESC, name ASC, receive_id ASC
                """
            ).fetchall()
        return [self._row_to_feishu_target(r) for r in rows]

    def get_feishu_target(self, receive_id: str) -> dict[str, Any] | None:
        clean = receive_id.strip()
        if not clean:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT receive_id, name, receive_id_type, enabled,
                       strategies_json, receive_all, receive_ops_alerts, updated_at
                FROM feishu_targets
                WHERE receive_id = ?
                """,
                (clean,),
            ).fetchone()
        return self._row_to_feishu_target(row) if row is not None else None

    def upsert_feishu_target(
        self,
        *,
        receive_id: str,
        name: str = "",
        receive_id_type: str = "auto",
        enabled: bool = True,
        strategies: list[str] | None = None,
        receive_all: bool = False,
        receive_ops_alerts: bool = False,
    ) -> dict[str, Any]:
        clean_id = receive_id.strip()
        if not clean_id or any(ch.isspace() or ch in ",，;" for ch in clean_id):
            raise ValueError("飞书目标 ID 不能为空且不能包含空格或逗号（例如 oc_xxx / ou_xxx）")
        rid_type = receive_id_type.strip().lower() or "auto"
        if rid_type not in ("auto", "chat_id", "open_id", "union_id", "user_id"):
            raise ValueError(f"不支持的 receive_id_type '{receive_id_type}'")
        norm_strats = list(
            dict.fromkeys(str(s).strip() for s in (strategies or []) if str(s).strip())
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_targets
                    (receive_id, name, receive_id_type, enabled, strategies_json,
                     receive_all, receive_ops_alerts, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(receive_id) DO UPDATE SET
                    name = excluded.name,
                    receive_id_type = excluded.receive_id_type,
                    enabled = excluded.enabled,
                    strategies_json = excluded.strategies_json,
                    receive_all = excluded.receive_all,
                    receive_ops_alerts = excluded.receive_ops_alerts,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_id,
                    name.strip(),
                    rid_type,
                    1 if enabled else 0,
                    json.dumps(norm_strats, ensure_ascii=False),
                    1 if receive_all else 0,
                    1 if receive_ops_alerts else 0,
                    now_iso,
                ),
            )
        return self.get_feishu_target(clean_id) or {}

    def delete_feishu_target(self, receive_id: str) -> bool:
        clean = receive_id.strip()
        if not clean:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM feishu_targets WHERE receive_id = ?", (clean,))
            return int(cur.rowcount or 0) > 0

    def sync_strategy_feishu_targets(
        self,
        strategy_name: str,
        subscribed_target_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Sync one strategy's membership across all non-`receive_all` Feishu targets."""
        sname = strategy_name.strip()
        if not sname:
            return self.list_feishu_targets()
        want = {rid.strip() for rid in subscribed_target_ids if rid and rid.strip()}
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receive_id, strategies_json, receive_all
                FROM feishu_targets
                WHERE receive_all = 0
                """
            ).fetchall()
            for r in rows:
                rid = str(r["receive_id"]).strip()
                try:
                    cur = [str(x).strip() for x in json.loads(r["strategies_json"] or "[]") if str(x).strip()]
                except json.JSONDecodeError:
                    cur = []
                if rid in want:
                    if sname not in cur:
                        cur.append(sname)
                    else:
                        continue
                else:
                    if sname in cur:
                        cur = [x for x in cur if x != sname]
                    else:
                        continue
                conn.execute(
                    """
                    UPDATE feishu_targets
                    SET strategies_json = ?, updated_at = ?
                    WHERE receive_id = ?
                    """,
                    (json.dumps(cur, ensure_ascii=False), now_iso, rid),
                )
        return self.list_feishu_targets()

    # --- Local Shadow Paper Trading Ledger (Dual-Write alongside Longbridge Paper Account) ---

    def get_paper_position(self, strategy: str, symbol: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT strategy, symbol, market, currency, quantity, avg_cost, entry_ts,
                       last_price, realized_pnl, total_fees, wins, losses, updated_at
                FROM paper_positions
                WHERE strategy = ? AND symbol = ?
                """,
                (strategy.strip(), symbol.upper().strip()),
            ).fetchone()
        return dict(row) if row is not None else None

    def record_paper_ledger_trade(
        self,
        *,
        trade_id: str,
        strategy: str,
        symbol: str,
        market: str,
        currency: str,
        side: str,
        quantity: int,
        fill_price: float,
        fees: float = 0.0,
        broker_order_id: str | None = None,
        broker_status: str = "",
        reason: str = "",
        executed_at: str | None = None,
    ) -> dict[str, Any]:
        """Atomically & idempotently record one dual-written paper trade and update strategy position/PnL."""
        strat = strategy.strip()
        sym = symbol.upper().strip()
        mkt = market.upper().strip()
        side_up = side.upper().strip()
        now_iso = executed_at or datetime.now(timezone.utc).isoformat()
        qty = max(int(quantity), 0)
        px = float(fill_price)
        fee = max(float(fees), 0.0)

        with self._connect() as conn:
            exists = conn.execute(
                "SELECT trade_id, realized_pnl, return_pct FROM paper_trades WHERE trade_id = ?",
                (trade_id,),
            ).fetchone()
            if exists is not None:
                return {
                    "recorded": False,
                    "duplicate": True,
                    "trade_id": trade_id,
                    "realized_pnl": exists["realized_pnl"],
                    "return_pct": exists["return_pct"],
                }

            pos = conn.execute(
                """
                SELECT quantity, avg_cost, entry_ts, realized_pnl, total_fees, wins, losses
                FROM paper_positions
                WHERE strategy = ? AND symbol = ?
                """,
                (strat, sym),
            ).fetchone()
            cur_qty = int(pos["quantity"]) if pos else 0
            cur_avg = float(pos["avg_cost"]) if pos else 0.0
            cur_entry_ts = str(pos["entry_ts"]) if (pos and pos["entry_ts"]) else None
            cur_rpnl = float(pos["realized_pnl"]) if pos else 0.0
            cur_fees = float(pos["total_fees"]) if pos else 0.0
            cur_wins = int(pos["wins"]) if pos else 0
            cur_losses = int(pos["losses"]) if pos else 0

            trade_rpnl: float | None = None
            trade_ret_pct: float | None = None

            if side_up == "BUY":
                if qty <= 0:
                    return {"recorded": False, "reason": "qty_zero"}
                new_qty = cur_qty + qty
                new_cost = ((cur_qty * cur_avg) + (qty * px + fee)) / new_qty if new_qty > 0 else 0.0
                new_entry_ts = cur_entry_ts or now_iso
                new_rpnl = cur_rpnl
                new_wins, new_losses = cur_wins, cur_losses
            else:
                sell_qty = min(qty, cur_qty) if cur_qty > 0 else 0
                if sell_qty <= 0:
                    return {"recorded": False, "reason": "no_local_position"}
                qty = sell_qty
                cost_basis = sell_qty * cur_avg
                proceeds = sell_qty * px - fee
                trade_rpnl = round(proceeds - cost_basis, 4)
                trade_ret_pct = round((trade_rpnl / cost_basis) * 100.0, 3) if cost_basis > 0 else 0.0
                new_qty = cur_qty - sell_qty
                new_cost = cur_avg if new_qty > 0 else 0.0
                new_entry_ts = cur_entry_ts if new_qty > 0 else None
                new_rpnl = round(cur_rpnl + trade_rpnl, 4)
                new_wins = cur_wins + (1 if trade_rpnl > 0 else 0)
                new_losses = cur_losses + (1 if trade_rpnl <= 0 else 0)

            new_fees = round(cur_fees + fee, 4)
            conn.execute(
                """
                INSERT INTO paper_positions (
                    strategy, symbol, market, currency, quantity, avg_cost, entry_ts,
                    last_price, realized_pnl, total_fees, wins, losses, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strategy, symbol) DO UPDATE SET
                    quantity = excluded.quantity,
                    avg_cost = excluded.avg_cost,
                    entry_ts = excluded.entry_ts,
                    last_price = excluded.last_price,
                    realized_pnl = excluded.realized_pnl,
                    total_fees = excluded.total_fees,
                    wins = excluded.wins,
                    losses = excluded.losses,
                    updated_at = excluded.updated_at
                """,
                (
                    strat,
                    sym,
                    mkt,
                    currency.upper(),
                    new_qty,
                    round(new_cost, 6),
                    new_entry_ts,
                    round(px, 6),
                    new_rpnl,
                    new_fees,
                    new_wins,
                    new_losses,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO paper_trades (
                    trade_id, strategy, symbol, market, currency, side, quantity, fill_price,
                    fees, realized_pnl, return_pct, broker_order_id, broker_status, reason, executed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_id,
                    strat,
                    sym,
                    mkt,
                    currency.upper(),
                    side_up,
                    qty,
                    round(px, 6),
                    round(fee, 4),
                    trade_rpnl,
                    trade_ret_pct,
                    broker_order_id,
                    broker_status,
                    reason,
                    now_iso,
                ),
            )

        return {
            "recorded": True,
            "duplicate": False,
            "trade_id": trade_id,
            "quantity": qty,
            "fill_price": round(px, 4),
            "fees": round(fee, 4),
            "realized_pnl": trade_rpnl,
            "return_pct": trade_ret_pct,
            "position_qty_after": new_qty,
        }

    def list_paper_positions(self, *, only_open: bool = False) -> list[dict[str, Any]]:
        where = "WHERE quantity > 0" if only_open else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT strategy, symbol, market, currency, quantity, avg_cost, entry_ts,
                       last_price, realized_pnl, total_fees, wins, losses, updated_at
                FROM paper_positions
                {where}
                ORDER BY (quantity > 0) DESC, updated_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_paper_trades(self, limit: int = 50, strategy: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if strategy:
                rows = conn.execute(
                    """
                    SELECT * FROM paper_trades
                    WHERE strategy = ?
                    ORDER BY executed_at DESC
                    LIMIT ?
                    """,
                    (strategy.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM paper_trades ORDER BY executed_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]


class AsyncSlidingWindowLimiter:
    """Async sliding-window + optional per-key cooldown limiter.

    Defaults tailored to Longbridge OpenAPI official limits:
    - History candlesticks: 55 calls / 30s (official cap: 60 / 30s) + 120ms per-symbol spacing
    - Trade API: 25 calls / 30s (official cap: 30 / 30s) + 50ms global min spacing
    """

    def __init__(
        self,
        max_calls: int,
        window_seconds: float,
        min_interval_seconds: float = 0.0,
        per_key_interval_seconds: float = 0.0,
    ) -> None:
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self.min_interval_seconds = min_interval_seconds
        self.per_key_interval_seconds = per_key_interval_seconds
        self._timestamps: deque[float] = deque()
        self._last_global: float = 0.0
        self._last_by_key: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, key: str | None = None) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._timestamps and (now - self._timestamps[0]) >= self.window_seconds:
                    self._timestamps.popleft()

                wait_for = 0.0
                if len(self._timestamps) >= self.max_calls:
                    wait_for = max(wait_for, self.window_seconds - (now - self._timestamps[0]) + 0.01)

                if self.min_interval_seconds > 0 and self._last_global > 0:
                    elapsed = now - self._last_global
                    if elapsed < self.min_interval_seconds:
                        wait_for = max(wait_for, self.min_interval_seconds - elapsed)

                if key and self.per_key_interval_seconds > 0 and key in self._last_by_key:
                    elapsed_k = now - self._last_by_key[key]
                    if elapsed_k < self.per_key_interval_seconds:
                        wait_for = max(wait_for, self.per_key_interval_seconds - elapsed_k)

                if wait_for <= 0.0:
                    self._timestamps.append(now)
                    self._last_global = now
                    if key:
                        self._last_by_key[key] = now
                    return

            await asyncio.sleep(wait_for)


def make_history_kline_limiter() -> AsyncSlidingWindowLimiter:
    """History candlestick limiter: 55 calls / 30s + 120ms per-symbol gap."""
    return AsyncSlidingWindowLimiter(
        max_calls=55,
        window_seconds=30.0,
        min_interval_seconds=0.05,
        per_key_interval_seconds=0.12,
    )


def make_trade_api_limiter() -> AsyncSlidingWindowLimiter:
    """Trade API limiter: 25 calls / 30s + 50ms global spacing (SDK does not auto-throttle)."""
    return AsyncSlidingWindowLimiter(
        max_calls=25,
        window_seconds=30.0,
        min_interval_seconds=0.05,
    )
