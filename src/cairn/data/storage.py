"""Local minute-bar deterministic cache built on partitioned Parquet + DuckDB SQL.

Design principles:
- Historical unadjusted (`NoAdjust`) OHLCV bars are immutable once closed, so we
  cache them locally in yearly Parquet partitions under:
    data/cache/bars/{market}/{period}/{session}/{symbol_safe}/{year}.parquet
- DuckDB queries Parquet partitions directly with zero lock contention, allowing
  `cairn backtest` to read concurrently while `cairn monitor` appends live bars.
- Dynamic forward adjustment is computed at read time from `corp_actions` in
  `StateDatabase`, avoiding retroactive price discontinuities when new dividends
  or splits occur after historical caching.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

import duckdb
import polars as pl

from cairn.core.models import (
    MARKET_TIMEZONES,
    AdjustMode,
    Bar,
    CorpAction,
    Market,
    Period,
    TradeSessionFilter,
    normalize_volume,
    resolve_trading_date_str,
)
from cairn.data.quota import StateDatabase

BAR_SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.String,
    "market": pl.String,
    "period": pl.String,
    "timestamp": pl.Datetime("us", time_zone="UTC"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Int64,
    "raw_volume": pl.Int64,
    "turnover": pl.Float64,
    "session": pl.String,
}


def _safe_symbol(symbol: str) -> str:
    return symbol.upper().replace("/", "_")


@contextmanager
def _symbol_write_lock(sym_dir: Path) -> Iterator[None]:
    """Cross-process + cross-thread exclusive lock for atomic Parquet read-modify-write."""
    sym_dir.mkdir(parents=True, exist_ok=True)
    lock_path = sym_dir / ".write.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fp:
        if fcntl is not None:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


__all__ = ["BAR_SCHEMA", "MARKET_TIMEZONES", "MarketDataStore", "normalize_volume"]


class MarketDataStore:
    """Local deterministic minute/daily bar cache backed by Parquet + DuckDB."""

    def __init__(self, data_dir: Path, state_db: StateDatabase) -> None:
        self.data_dir = data_dir
        self.bars_root = data_dir / "cache" / "bars"
        self.bars_root.mkdir(parents=True, exist_ok=True)
        self.state_db = state_db

    def _symbol_dir(
        self,
        market: Market,
        period: Period,
        session: TradeSessionFilter,
        symbol: str,
    ) -> Path:
        return self.bars_root / market.value / period.value / session.value / _safe_symbol(symbol)

    def _partition_path(
        self,
        market: Market,
        period: Period,
        session: TradeSessionFilter,
        symbol: str,
        year: int,
    ) -> Path:
        return self._symbol_dir(market, period, session, symbol) / f"{year}.parquet"

    def save_bars(
        self,
        bars: list[Bar],
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        history_floor_date: str | None = None,
    ) -> int:
        """Upsert raw unadjusted bars into yearly Parquet partitions atomically.

        Returns the number of unique bars currently cached for the affected series.
        """
        if not bars:
            return 0

        # Group by (symbol, market, period), dropping corrupt zero/non-finite price placeholder bars
        grouped: dict[tuple[str, Market, Period], list[Bar]] = {}
        for b in bars:
            o, h, l, c = float(b.open), float(b.high), float(b.low), float(b.close)
            if not (o > 0 and h > 0 and l > 0 and c > 0 and o == o and h == h and l == l and c == c):
                continue
            key = (b.symbol.upper(), b.market, b.period)
            grouped.setdefault(key, []).append(b)

        total_rows_written = 0
        for (symbol, market, period), group_bars in grouped.items():
            opens = [float(b.open) for b in group_bars]
            closes = [float(b.close) for b in group_bars]
            # Enforce OHLCV structural invariants at ingestion:
            # 1) high >= max(open, close) and low <= min(open, close) (prevents opening-auction OHLC inversions)
            # 2) volume >= 0 and turnover >= 0 (prevents upstream negative delta turnover glitches)
            highs = [max(float(b.high), o, c) for b, o, c in zip(group_bars, opens, closes)]
            lows = [min(float(b.low), o, c) for b, o, c in zip(group_bars, opens, closes)]
            vols = [max(0, int(b.volume)) for b in group_bars]
            raw_vols = [max(0, int(b.raw_volume)) for b in group_bars]
            turnovers = [
                max(0.0, float(b.turnover)) if float(b.turnover) == float(b.turnover) else 0.0
                for b in group_bars
            ]
            new_df = pl.DataFrame(
                {
                    "symbol": [symbol] * len(group_bars),
                    "market": [market.value] * len(group_bars),
                    "period": [period.value] * len(group_bars),
                    "timestamp": [b.timestamp.astimezone(timezone.utc) for b in group_bars],
                    "open": opens,
                    "high": highs,
                    "low": lows,
                    "close": closes,
                    "volume": vols,
                    "raw_volume": raw_vols,
                    "turnover": turnovers,
                    "session": [b.session for b in group_bars],
                },
                schema=BAR_SCHEMA,
            )

            years = new_df.select(pl.col("timestamp").dt.year().unique()).to_series().to_list()
            sym_dir = self._symbol_dir(market, period, session, symbol)

            with _symbol_write_lock(sym_dir):
                for year in years:
                    year_new = new_df.filter(pl.col("timestamp").dt.year() == year)
                    part_path = self._partition_path(market, period, session, symbol, int(year))

                    if part_path.exists():
                        existing = pl.read_parquet(part_path).cast(BAR_SCHEMA)
                        merged = (
                            pl.concat([existing, year_new], how="vertical")
                            .unique(subset=["timestamp"], keep="last")
                            .sort("timestamp")
                        )
                    else:
                        merged = year_new.unique(subset=["timestamp"], keep="last").sort("timestamp")

                    tmp_path = part_path.with_name(
                        f"{part_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
                    )
                    try:
                        merged.write_parquet(tmp_path, compression="zstd")
                        os.replace(tmp_path, part_path)
                    except Exception:
                        tmp_path.unlink(missing_ok=True)
                        raise

                # Recompute accurate cache bounds across all yearly partitions for this series
                stats = self.get_series_bounds(symbol, period, session)
            if stats:
                self.state_db.upsert_sync_coverage(
                    symbol=symbol,
                    period=period.value,
                    session=session.value,
                    earliest_ts=stats["earliest_ts"],
                    latest_ts=stats["latest_ts"],
                    bar_count=stats["bar_count"],
                    history_floor_date=history_floor_date,
                )
                total_rows_written += stats["bar_count"]

        return total_rows_written

    def get_series_bounds(
        self,
        symbol: str,
        period: Period,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
    ) -> dict[str, object] | None:
        sym = symbol.upper()
        market = Market.from_symbol(sym)
        sym_dir = self._symbol_dir(market, period, session, sym)
        files = sorted(sym_dir.glob("*.parquet"))
        if not files:
            return None

        glob_expr = str(sym_dir / "*.parquet")
        with duckdb.connect(database=":memory:") as con:
            row = con.execute(
                """
                SELECT MIN(timestamp), MAX(timestamp), COUNT(*)
                FROM read_parquet(?)
                """,
                [glob_expr],
            ).fetchone()
        if not row or row[2] == 0:
            return None

        earliest, latest, count = row
        if earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=timezone.utc)
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=timezone.utc)
        return {
            "earliest_ts": earliest.astimezone(timezone.utc),
            "latest_ts": latest.astimezone(timezone.utc),
            "bar_count": int(count),
        }

    def load_bars_df(
        self,
        symbol: str,
        period: Period,
        start: datetime | None = None,
        end: datetime | None = None,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        adjust: AdjustMode = AdjustMode.NONE,
    ) -> pl.DataFrame:
        """Load cached bars via DuckDB SQL (zero lock contention) with optional forward adjustment."""
        sym = symbol.upper()
        market = Market.from_symbol(sym)
        sym_dir = self._symbol_dir(market, period, session, sym)
        if not sym_dir.exists() or not any(sym_dir.glob("*.parquet")):
            return pl.DataFrame(schema=BAR_SCHEMA)

        glob_expr = str(sym_dir / "*.parquet")
        clauses = ["1=1"]
        params: list[object] = [glob_expr]

        if start is not None:
            start_utc = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start.astimezone(timezone.utc)
            clauses.append("timestamp >= ?")
            params.append(start_utc)
        if end is not None:
            end_utc = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end.astimezone(timezone.utc)
            clauses.append("timestamp <= ?")
            params.append(end_utc)

        where_sql = " AND ".join(clauses)
        query = f"""
            SELECT symbol, market, period, timestamp, open, high, low, close,
                   volume, raw_volume, turnover, session
            FROM read_parquet(?)
            WHERE {where_sql}
            ORDER BY timestamp ASC
        """
        with duckdb.connect(database=":memory:") as con:
            arrow_tbl = con.sql(query, params=params).to_arrow_table()
        df = pl.from_arrow(arrow_tbl)
        if not isinstance(df, pl.DataFrame) or df.is_empty():
            return pl.DataFrame(schema=BAR_SCHEMA)

        df = df.cast(BAR_SCHEMA)

        if adjust == AdjustMode.FORWARD:
            actions = self.state_db.get_corp_actions(sym)
            if actions:
                df = apply_forward_adjust(df, market, actions)

        return df

    def load_bars(
        self,
        symbol: str,
        period: Period,
        start: datetime | None = None,
        end: datetime | None = None,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        adjust: AdjustMode = AdjustMode.NONE,
    ) -> list[Bar]:
        df = self.load_bars_df(symbol, period, start=start, end=end, session=session, adjust=adjust)
        if df.is_empty():
            return []
        return [
            Bar(
                symbol=r["symbol"],
                market=Market(r["market"]),
                period=Period(r["period"]),
                timestamp=r["timestamp"],
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=int(r["volume"]),
                raw_volume=int(r["raw_volume"]),
                turnover=float(r["turnover"]),
                session=str(r["session"]),
            )
            for r in df.iter_rows(named=True)
        ]

    def query_sql(self, sql: str) -> pl.DataFrame:
        """Run arbitrary DuckDB analytical SQL over the local Parquet cache."""
        with duckdb.connect(database=":memory:") as con:
            res = con.sql(sql).to_arrow_table()
        df = pl.from_arrow(res)
        return df if isinstance(df, pl.DataFrame) else pl.DataFrame()

    def disk_usage_bytes(self) -> int:
        total = 0
        for p in self.bars_root.rglob("*.parquet"):
            total += p.stat().st_size
        return total


def apply_forward_adjust(
    df: pl.DataFrame,
    market: Market,
    actions: list[CorpAction],
) -> pl.DataFrame:
    """Compute multiplicative forward-adjusted prices from raw NoAdjust OHLCV + CorpActions.

    For each ex-date in chronological order:
      - Bars strictly BEFORE ex_date (in local market calendar date) are scaled by:
        1) split_ratio: price /= split_ratio, volume *= split_ratio
        2) cash_dividend: multiplicative factor = max((pre_close - div) / pre_close, 0.01)
           where pre_close is the last bar's unadjusted close strictly before ex_date.
    Multiplicative scaling avoids negative historical prices on long time horizons.
    """
    if df.is_empty() or not actions:
        return df

    timestamps = df["timestamp"].to_list()
    sessions = df["session"].to_list() if "session" in df.columns else [None] * len(timestamps)
    local_dates = [
        resolve_trading_date_str(ts, market, sess)
        for ts, sess in zip(timestamps, sessions)
    ]
    closes = df["close"].to_list()
    n = len(local_dates)

    price_factors = [1.0] * n
    vol_factors = [1.0] * n

    sorted_actions = sorted(actions, key=lambda a: a.ex_date)
    for act in sorted_actions:
        if act.split_ratio <= 0:
            continue
        # Find last bar strictly before ex_date
        last_pre_idx = -1
        for i, d in enumerate(local_dates):
            if d < act.ex_date:
                last_pre_idx = i
            else:
                break
        if last_pre_idx < 0:
            continue

        pre_close = closes[last_pre_idx]
        div_factor = 1.0
        if act.cash_dividend > 0 and pre_close > 0:
            div_factor = max((pre_close - act.cash_dividend) / pre_close, 0.01)

        combined_price_factor = div_factor / act.split_ratio
        combined_vol_factor = act.split_ratio

        for i in range(last_pre_idx + 1):
            price_factors[i] *= combined_price_factor
            vol_factors[i] *= combined_vol_factor

    pf = pl.Series("_pf", price_factors, dtype=pl.Float64)
    vf = pl.Series("_vf", vol_factors, dtype=pl.Float64)
    return df.with_columns(
        (pl.col("open") * pf).alias("open"),
        (pl.col("high") * pf).alias("high"),
        (pl.col("low") * pf).alias("low"),
        (pl.col("close") * pf).alias("close"),
        (pl.col("volume").cast(pl.Float64) * vf).round(0).cast(pl.Int64).alias("volume"),
    )
