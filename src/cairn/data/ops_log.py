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

                CREATE TABLE IF NOT EXISTS job_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_name TEXT NOT NULL,
                    trigger_source TEXT NOT NULL DEFAULT 'cli',
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_seconds REAL,
                    total_items INTEGER NOT NULL DEFAULT 0,
                    succeeded_items INTEGER NOT NULL DEFAULT 0,
                    failed_items INTEGER NOT NULL DEFAULT 0,
                    retries_total INTEGER NOT NULL DEFAULT 0,
                    alert_sent INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_job_runs_job_started
                    ON job_runs(job_name, started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_job_runs_started
                    ON job_runs(started_at DESC);

                CREATE TABLE IF NOT EXISTS verified_gaps (
                    gap_key TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    period TEXT NOT NULL,
                    session TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    start_ts TEXT NOT NULL,
                    end_ts TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'upstream_empty',
                    verified_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_verified_gaps_symbol_date
                    ON verified_gaps(symbol, trade_date DESC);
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
            conn.execute("DELETE FROM job_runs WHERE started_at < ?", (cutoff,))
            return int(cur.rowcount or 0)

    # --- Scheduled / Batch Ops Job Runs ---

    def start_job_run(
        self,
        *,
        job_name: str,
        trigger_source: str = "cli",
        total_items: int = 0,
        meta: dict[str, Any] | None = None,
        started_at: str | None = None,
    ) -> int:
        ts = started_at or datetime.now(timezone.utc).isoformat()
        meta_json = json.dumps(meta or {}, ensure_ascii=False, default=str)[:4000]
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO job_runs (
                    job_name, trigger_source, status, started_at, total_items, meta_json
                ) VALUES (?, ?, 'running', ?, ?, ?)
                """,
                (
                    job_name.strip()[:128] or "unknown",
                    trigger_source.strip()[:64] or "cli",
                    ts,
                    max(0, int(total_items)),
                    meta_json,
                ),
            )
            return int(cur.lastrowid or 0)

    def finish_job_run(
        self,
        run_id: int,
        *,
        status: str,
        total_items: int | None = None,
        succeeded_items: int = 0,
        failed_items: int = 0,
        retries_total: int = 0,
        alert_sent: bool = False,
        summary: str = "",
        error_message: str = "",
        duration_seconds: float | None = None,
        meta: dict[str, Any] | None = None,
        finished_at: str | None = None,
    ) -> None:
        ts = finished_at or datetime.now(timezone.utc).isoformat()
        sets = [
            "status = ?",
            "finished_at = ?",
            "succeeded_items = ?",
            "failed_items = ?",
            "retries_total = ?",
            "alert_sent = ?",
            "summary = ?",
            "error_message = ?",
        ]
        params: list[Any] = [
            status.strip()[:32] or "ok",
            ts,
            max(0, int(succeeded_items)),
            max(0, int(failed_items)),
            max(0, int(retries_total)),
            1 if alert_sent else 0,
            (summary or "")[:1000],
            (error_message or "")[:2000],
        ]
        if total_items is not None:
            sets.append("total_items = ?")
            params.append(max(0, int(total_items)))
        if duration_seconds is not None:
            sets.append("duration_seconds = ?")
            params.append(round(float(duration_seconds), 2))
        if meta is not None:
            sets.append("meta_json = ?")
            params.append(json.dumps(meta, ensure_ascii=False, default=str)[:4000])
        params.append(int(run_id))

        with self._connect() as conn:
            conn.execute(f"UPDATE job_runs SET {', '.join(sets)} WHERE id = ?", params)

    def list_job_runs(
        self,
        *,
        job_name: str | None = None,
        since_hours: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 500))
        clauses = ["1=1"]
        params: list[Any] = []
        if job_name and job_name.strip():
            clauses.append("job_name = ?")
            params.append(job_name.strip())
        if since_hours is not None and since_hours > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=int(since_hours))).isoformat()
            clauses.append("started_at >= ?")
            params.append(cutoff)
        params.append(eff_limit)

        sql = f"""
            SELECT id, job_name, trigger_source, status, started_at, finished_at,
                   duration_seconds, total_items, succeeded_items, failed_items,
                   retries_total, alert_sent, summary, error_message, meta_json
            FROM job_runs
            WHERE {' AND '.join(clauses)}
            ORDER BY started_at DESC, id DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["alert_sent"] = bool(item.get("alert_sent"))
            try:
                item["meta"] = json.loads(item.pop("meta_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["meta"] = {}
            out.append(item)
        return out

    def get_error_hotspots(self, *, hours: int = 24, limit: int = 20) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat()
        eff_limit = max(1, min(int(limit), 100))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    source,
                    endpoint,
                    error_type,
                    COUNT(*) AS cnt,
                    MIN(created_at) AS first_at,
                    MAX(created_at) AS last_at,
                    MAX(message) AS sample_message
                FROM api_error_logs
                WHERE created_at >= ?
                GROUP BY source, endpoint, error_type
                ORDER BY cnt DESC, last_at DESC
                LIMIT ?
                """,
                (cutoff, eff_limit),
            ).fetchall()
        return [
            {
                "source": str(r["source"]),
                "endpoint": str(r["endpoint"]),
                "error_type": str(r["error_type"]),
                "count": int(r["cnt"]),
                "first_at": r["first_at"],
                "last_at": r["last_at"],
                "sample_message": str(r["sample_message"] or "")[:300],
            }
            for r in rows
        ]

    def get_ops_report(self, *, hours: int = 24, recent_limit: int = 30) -> dict[str, Any]:
        eff_hours = max(1, int(hours))
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=eff_hours)).isoformat()
        with self._connect() as conn:
            window_err_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM api_error_logs WHERE created_at >= ?",
                    (cutoff,),
                ).fetchone()[0]
            )
            by_source_window = conn.execute(
                """
                SELECT source, COUNT(*) AS cnt, MAX(created_at) AS last_at
                FROM api_error_logs
                WHERE created_at >= ?
                GROUP BY source
                ORDER BY cnt DESC
                """,
                (cutoff,),
            ).fetchall()
            latest_job_rows = conn.execute(
                """
                SELECT r.*
                FROM job_runs r
                INNER JOIN (
                    SELECT job_name, MAX(id) AS max_id
                    FROM job_runs
                    GROUP BY job_name
                ) latest ON r.id = latest.max_id
                ORDER BY r.started_at DESC
                """
            ).fetchall()
            recent_err_rows = conn.execute(
                """
                SELECT id, source, endpoint, method, status_code, error_type,
                       message, context_json, duration_ms, created_at
                FROM api_error_logs
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff, max(1, min(int(recent_limit), 200))),
            ).fetchall()

        latest_by_job: list[dict[str, Any]] = []
        for r in latest_job_rows:
            item = dict(r)
            item["alert_sent"] = bool(item.get("alert_sent"))
            try:
                item["meta"] = json.loads(item.pop("meta_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["meta"] = {}
            latest_by_job.append(item)

        recent_errors: list[dict[str, Any]] = []
        for r in recent_err_rows:
            item = dict(r)
            try:
                item["context"] = json.loads(item.pop("context_json", "{}") or "{}")
            except json.JSONDecodeError:
                item["context"] = {}
            recent_errors.append(item)

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_hours": eff_hours,
            "db_path": str(self.db_path),
            "summary": self.get_summary(),
            "window_error_count": window_err_total,
            "window_by_source": [
                {"source": str(r["source"]), "count": int(r["cnt"]), "last_at": r["last_at"]}
                for r in by_source_window
            ],
            "hotspots": self.get_error_hotspots(hours=eff_hours, limit=20),
            "recent_errors": recent_errors,
            "recent_job_runs": self.list_job_runs(since_hours=eff_hours, limit=30),
            "latest_by_job": latest_by_job,
            "verified_gaps_count": self.count_verified_gaps(),
        }

    # --- Verified Upstream-Empty Bar Gaps (prevents re-fetching zero-trade/halted minutes daily) ---

    def mark_verified_gap(
        self,
        *,
        gap_key: str,
        symbol: str,
        period: str,
        session: str,
        trade_date: str,
        start_ts: str,
        end_ts: str,
        reason: str = "upstream_empty",
        verified_at: str | None = None,
    ) -> None:
        ts = verified_at or datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO verified_gaps (
                    gap_key, symbol, period, session, trade_date,
                    start_ts, end_ts, reason, verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(gap_key) DO UPDATE SET
                    reason = excluded.reason,
                    verified_at = excluded.verified_at
                """,
                (
                    gap_key.strip()[:256],
                    symbol.strip().upper()[:32],
                    period.strip()[:16],
                    session.strip()[:16],
                    trade_date.strip()[:16],
                    start_ts.strip()[:64],
                    end_ts.strip()[:64],
                    reason.strip()[:128],
                    ts,
                ),
            )

    def get_verified_gap_keys(self, *, symbol: str | None = None) -> set[str]:
        with self._connect() as conn:
            if symbol and symbol.strip():
                rows = conn.execute(
                    "SELECT gap_key FROM verified_gaps WHERE symbol = ?",
                    (symbol.strip().upper(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT gap_key FROM verified_gaps").fetchall()
        return {str(r["gap_key"]) for r in rows}

    def count_verified_gaps(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM verified_gaps").fetchone()[0])
