"""Isolated SQLite WAL database (`cairn_ops.sqlite`) for API failure & operational diagnostics logs.

Kept strictly separate from `cairn_state.sqlite` so high-volume upstream errors or network outages
never contend with core quota/watermark/user-preference writes or bloat cloud state snapshots.
Supports rolling retention pruning (default 30 days).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class OpsLogDatabase:
    """SQLite (WAL mode) operational error & diagnostics store (`cairn_ops.sqlite`)."""

    def __init__(self, db_path: Path, *, default_retention_days: int = 30) -> None:
        self.db_path = db_path
        self.default_retention_days = max(1, int(default_retention_days))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS api_error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    method TEXT NOT NULL DEFAULT '',
                    status_code INTEGER,
                    error_type TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    context_json TEXT NOT NULL DEFAULT '{}',
                    duration_ms REAL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_api_error_logs_created_at
                    ON api_error_logs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_api_error_logs_source_created
                    ON api_error_logs(source, created_at DESC);
                """
            )

    def record_api_error(
        self,
        *,
        source: str,
        endpoint: str,
        method: str = "",
        status_code: int | None = None,
        error_type: str = "",
        message: str = "",
        context: dict[str, Any] | None = None,
        duration_ms: float | None = None,
        created_at: str | None = None,
    ) -> int:
        ts = created_at or datetime.now(timezone.utc).isoformat()
        clean_msg = (message or "")[:2000]
        ctx_json = json.dumps(context or {}, ensure_ascii=False, default=str)[:4000]
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO api_error_logs (
                    source, endpoint, method, status_code, error_type,
                    message, context_json, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source.strip()[:64] or "unknown",
                    endpoint.strip()[:512],
                    method.strip().upper()[:16],
                    int(status_code) if status_code is not None else None,
                    error_type.strip()[:128],
                    clean_msg,
                    ctx_json,
                    round(float(duration_ms), 2) if duration_ms is not None else None,
                    ts,
                ),
            )
            return int(cur.lastrowid or 0)

    def safe_record_api_error(self, **kwargs: Any) -> int | None:
        """Best-effort wrapper that never raises into business request paths."""
        try:
            return self.record_api_error(**kwargs)
        except Exception:
            return None

    def list_api_errors(
        self,
        *,
        source: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 500))
        clauses = ["1=1"]
        params: list[Any] = []
        if source and source.strip():
            clauses.append("source = ?")
            params.append(source.strip())
        params.append(eff_limit)

        sql = f"""
            SELECT id, source, endpoint, method, status_code, error_type,
                   message, context_json, duration_ms, created_at
            FROM api_error_logs
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["context"] = json.loads(item.pop("context_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["context"] = {}
            out.append(item)
        return out

    def get_summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM api_error_logs").fetchone()[0])
            by_source_rows = conn.execute(
                """
                SELECT source, COUNT(*) AS cnt, MAX(created_at) AS last_at
                FROM api_error_logs
                GROUP BY source
                ORDER BY cnt DESC
                """
            ).fetchall()
        return {
            "db_path": str(self.db_path),
            "retention_days": self.default_retention_days,
            "total": total,
            "by_source": [
                {"source": str(r["source"]), "count": int(r["cnt"]), "last_at": r["last_at"]}
                for r in by_source_rows
            ],
        }

    def prune_old_errors(self, retention_days: int | None = None) -> int:
        days = max(1, int(retention_days if retention_days is not None else self.default_retention_days))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM api_error_logs WHERE created_at < ?", (cutoff,))
            return int(cur.rowcount or 0)
