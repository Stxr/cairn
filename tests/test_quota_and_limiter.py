"""Unit tests for monthly quota ledger and dual sliding-window rate limiters."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from cairn.data.quota import AsyncSlidingWindowLimiter, QuotaBudgetExceededError, StateDatabase


def test_quota_ledger_dedup_and_budget(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    # First time querying 700.HK consumes 1 new slot
    assert db.record_symbol_query("700.HK", budget=2, month="2026-11") is True
    # Querying same symbol again in same month consumes 0 new slots
    assert db.record_symbol_query("700.hk", budget=2, month="2026-11") is False
    assert db.record_symbol_query("AAPL.US", budget=2, month="2026-11") is True

    # 3rd unique symbol exceeds budget=2
    with pytest.raises(QuotaBudgetExceededError):
        db.record_symbol_query("600519.SH", budget=2, month="2026-11")

    # Already-counted symbol STILL allowed even when budget is full!
    assert db.record_symbol_query("700.HK", budget=2, month="2026-11") is False

    # Next calendar month resets cleanly
    assert db.record_symbol_query("600519.SH", budget=2, month="2026-12") is True
    assert len(db.get_month_symbols("2026-11")) == 2
    assert len(db.get_month_symbols("2026-12")) == 1


def test_seed_month_symbols(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    added = db.seed_month_symbols(["700.HK", "AAPL.US", "700.hk"], month="2026-11")
    assert added == 2
    assert db.has_queried_symbol_this_month("700.HK", month="2026-11")


async def test_sliding_window_limiter_enforces_spacing() -> None:
    limiter = AsyncSlidingWindowLimiter(
        max_calls=3,
        window_seconds=0.15,
        per_key_interval_seconds=0.05,
    )
    t0 = time.monotonic()
    await limiter.acquire(key="AAPL.US")
    await limiter.acquire(key="AAPL.US")
    elapsed_same_key = time.monotonic() - t0
    assert elapsed_same_key >= 0.045

    await limiter.acquire(key="700.HK")
    # 4th call within 0.15s window must wait until 1st call expires
    await limiter.acquire(key="600519.SH")
    total_elapsed = time.monotonic() - t0
    assert total_elapsed >= 0.14
