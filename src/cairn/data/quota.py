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

from cairn.core.models import CorpAction, SecurityStatic, Signal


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
                """
            )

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
