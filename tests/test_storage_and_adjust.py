"""Unit tests for local Parquet + DuckDB minute-bar cache, CN volume normalization, and forward adjustment."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from cairn.core.models import AdjustMode, Bar, CorpAction, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore, normalize_volume


def _make_bar(symbol: str, ts: datetime, close: float, raw_vol: int = 100) -> Bar:
    market = Market.from_symbol(symbol)
    return Bar(
        symbol=symbol,
        market=market,
        period=Period.MIN_1,
        timestamp=ts,
        open=close,
        high=close * 1.01,
        low=close * 0.99,
        close=close,
        volume=normalize_volume(market, raw_vol),
        raw_volume=raw_vol,
        turnover=close * normalize_volume(market, raw_vol),
        session="Intraday",
    )


def test_cn_volume_normalization() -> None:
    assert normalize_volume(Market.CN, 398) == 39800
    assert normalize_volume(Market.HK, 398) == 398
    assert normalize_volume(Market.US, 398) == 398


def test_parquet_cache_upsert_dedup_and_duckdb_query(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)

    t0 = datetime(2026, 11, 20, 1, 30, tzinfo=timezone.utc)
    bars1 = [
        _make_bar("600519.SH", t0, 1500.0, raw_vol=10),
        _make_bar("600519.SH", t0 + timedelta(minutes=1), 1502.0, raw_vol=12),
    ]
    count1 = store.save_bars(bars1, session=TradeSessionFilter.INTRADAY)
    assert count1 == 2

    # Overlapping upsert: update minute 1, add minute 2
    bars2 = [
        _make_bar("600519.SH", t0 + timedelta(minutes=1), 1503.0, raw_vol=15),
        _make_bar("600519.SH", t0 + timedelta(minutes=2), 1505.0, raw_vol=20),
    ]
    count2 = store.save_bars(bars2, session=TradeSessionFilter.INTRADAY)
    assert count2 == 3

    loaded = store.load_bars("600519.SH", Period.MIN_1)
    assert len(loaded) == 3
    assert [b.close for b in loaded] == [1500.0, 1503.0, 1505.0]
    assert loaded[0].volume == 1000  # 10 lots * 100 shares
    assert loaded[0].raw_volume == 10

    cov = db.get_sync_coverage("600519.SH", "1m", "intraday")
    assert cov is not None
    assert cov["bar_count"] == 3


def test_dynamic_forward_adjust_split_and_dividend(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # Pre-split day (2025-06-09 US ET) close = 200.0; ex-date 2025-06-10 2-for-1 split -> price halves to 100.0
    bars = [
        _make_bar("AAPL.US", datetime(2025, 6, 9, 19, 59, tzinfo=timezone.utc), 200.0, raw_vol=500),
        _make_bar("AAPL.US", datetime(2025, 6, 10, 13, 30, tzinfo=timezone.utc), 100.0, raw_vol=1000),
    ]
    store.save_bars(bars)
    db.upsert_corp_actions([CorpAction(symbol="AAPL.US", ex_date="2025-06-10", cash_dividend=0.0, split_ratio=2.0)])

    # Raw cache remains immutable NoAdjust
    raw = store.load_bars("AAPL.US", Period.MIN_1, adjust=AdjustMode.NONE)
    assert raw[0].close == 200.0
    assert raw[1].close == 100.0

    # Dynamic forward adjust eliminates the artificial split gap
    adj = store.load_bars("AAPL.US", Period.MIN_1, adjust=AdjustMode.FORWARD)
    assert abs(adj[0].close - 100.0) < 1e-6
    assert abs(adj[1].close - 100.0) < 1e-6
    assert adj[0].volume == 1000


def test_concurrent_save_bars_preserves_all_updates_without_tmp_collision(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    base_ts = datetime(2026, 11, 27, 1, 30, tzinfo=timezone.utc)

    def _writer(worker_id: int) -> None:
        bars = [
            _make_bar("600519.SH", base_ts + timedelta(minutes=worker_id * 10 + i), 1470.0 + i, raw_vol=5)
            for i in range(10)
        ]
        store.save_bars(bars, session=TradeSessionFilter.INTRADAY)

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_writer, w) for w in range(6)]
        for f in futs:
            f.result()

    loaded = store.load_bars("600519.SH", Period.MIN_1)
    assert len(loaded) == 60
    sym_dir = tmp_path / "cache" / "bars" / "CN" / "1m" / "intraday" / "600519.SH"
    assert not list(sym_dir.glob("*.tmp*"))

