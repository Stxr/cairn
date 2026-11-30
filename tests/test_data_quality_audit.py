"""Offline unit tests for Cairn quantitative data-quality audit sentinel."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import polars as pl
from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import Bar, CorpAction, Market, Period, TradeSessionFilter
from cairn.data.quality_audit import audit_market_data_store
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.web.app import create_app


def _make_daily(
    symbol: str,
    closes: list[float],
    *,
    start: datetime = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc),
    turnover_scale: float = 1.0,
) -> list[Bar]:
    mkt = Market.from_symbol(symbol)
    bars: list[Bar] = []
    cur = start
    for c in closes:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        vol = 100_000
        bars.append(
            Bar(
                symbol=symbol,
                market=mkt,
                period=Period.DAY,
                timestamp=cur,
                open=c * 0.995,
                high=c * 1.01,
                low=c * 0.99,
                close=c,
                volume=vol,
                raw_volume=vol,
                turnover=c * vol * turnover_scale,
            )
        )
        cur += timedelta(days=1)
    return bars


def test_audit_passes_clean_store_and_recognizes_covered_split(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # 2-for-1 stock split on bar index 10 (price drops 200 -> 100), properly recorded in corp_actions
    closes = [200.0 + i for i in range(10)] + [105.0 + i * 0.5 for i in range(10)]
    bars = _make_daily("AAPL.US", closes)
    store.save_bars(bars)
    split_date = bars[10].timestamp.date().isoformat()
    db.upsert_corp_actions(
        [CorpAction(symbol="AAPL.US", ex_date=split_date, split_ratio=2.0, cash_dividend=0.0)]
    )

    rep = audit_market_data_store(
        store,
        db,
        now_utc=bars[-1].timestamp + timedelta(days=1),
    )
    assert rep.ok is True
    assert rep.error_count == 0
    assert rep.warning_count == 0
    assert rep.scanned_series == 1
    assert rep.scanned_bars == 20


def test_audit_detects_unexplained_split_cliff_and_ohlc_inversion(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # Unexplained 2-for-1 split cliff (no corp_actions)
    closes = [200.0] * 10 + [100.0] * 10
    split_bars = _make_daily("NVDA.US", closes)
    store.save_bars(split_bars)

    # Corrupted OHLC bar written directly to Parquet (simulating historical dirty data on disk)
    clean_seed = _make_daily("700.HK", [400.0])
    store.save_bars(clean_seed)
    pq_path = store._partition_path(Market.HK, Period.DAY, TradeSessionFilter.INTRADAY, "700.HK", 2026)
    corrupted_df = pl.read_parquet(pq_path).with_columns(
        pl.lit(390.0).alias("high"),  # inverted: high < open/close
    )
    corrupted_df.write_parquet(pq_path)

    # Also verify MarketDataStore.save_bars sanitizes incoming inverted OHLC & negative turnover
    dirty_incoming = Bar(
        symbol="9988.HK",
        market=Market.HK,
        period=Period.DAY,
        timestamp=datetime(2026, 10, 5, 0, 0, tzinfo=timezone.utc),
        open=100.0,
        high=98.0,
        low=101.0,
        close=99.0,
        volume=10_000,
        raw_volume=10_000,
        turnover=-5000.0,
    )
    store.save_bars([dirty_incoming])
    sanitized = store.load_bars("9988.HK", Period.DAY)[0]
    assert sanitized.high == 100.0
    assert sanitized.low == 99.0
    assert sanitized.turnover == 0.0

    rep = audit_market_data_store(
        store,
        db,
        now_utc=split_bars[-1].timestamp + timedelta(days=1),
    )
    assert rep.ok is False
    categories = {i.category for i in rep.issues}
    assert "unexplained_cliff" in categories
    assert "ohlcv_invalid" in categories

    cliff_issue = next(i for i in rep.issues if i.category == "unexplained_cliff")
    assert cliff_issue.symbol == "NVDA.US"
    assert cliff_issue.severity == "error"
    assert cliff_issue.details["matched_split_ratio"] == 0.5


def test_audit_detects_ssot_violation_turnover_mismatch_and_coverage_drift(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "cairn_state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # 1. Forbidden parallel K-line parquet under macro/index_daily/
    forbidden_dir = tmp_path / "macro" / "index_daily"
    forbidden_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"trade_date": ["20261001"], "close": [4000.0]}).write_parquet(
        forbidden_dir / "000300.SH.parquet"
    )

    # 2. Turnover 100x unit mismatch (e.g., lots vs shares bug)
    bad_turnover_bars = _make_daily("600519.SH", [1500.0 + i for i in range(15)], turnover_scale=0.005)
    store.save_bars(bad_turnover_bars)

    # 3. Missing Parquet file for registered sync_coverage
    ghost_bars = _make_daily("9988.HK", [100.0 + i for i in range(5)])
    store.save_bars(ghost_bars)
    ghost_dir = store._symbol_dir(Market.HK, Period.DAY, TradeSessionFilter.INTRADAY, "9988.HK")
    for pq in ghost_dir.glob("*.parquet"):
        pq.unlink()

    rep = audit_market_data_store(
        store,
        db,
        now_utc=bad_turnover_bars[-1].timestamp + timedelta(days=1),
    )
    assert rep.ok is False
    by_cat = {i.category: i for i in rep.issues}
    assert "ssot_violation" in by_cat
    assert "suspicious_turnover" in by_cat
    assert "coverage_drift" in by_cat


def test_web_api_ops_audit_endpoint(tmp_path: Path) -> None:
    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    bars = _make_daily("700.HK", [400.0 + i for i in range(15)])
    store.save_bars(bars)

    app = create_app(
        settings=cfg,
        state_db=db,
        store=store,
        dist_dir=tmp_path / "nonexistent_dist",
    )
    client = TestClient(app)

    r = client.get("/api/ops/audit", params={"market": "HK", "period": "day", "stale_days": 0})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["scanned_series"] == 1
    assert body["scanned_bars"] == 15
    assert body["error_count"] == 0
