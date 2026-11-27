"""Unit tests for Feishu signing, SignalDispatcher cooldown, and HistorySyncer cache-first logic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from cairn.core.models import Market, Period, Signal, SignalSide, TradeSessionFilter
from cairn.data.quota import AsyncSlidingWindowLimiter, StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.notify.dispatcher import (
    BaseNotifier,
    FeishuWebhookNotifier,
    SignalDispatcher,
    compute_feishu_sign,
)


class MemoryNotifier(BaseNotifier):
    name = "memory"

    def __init__(self) -> None:
        self.sent: list[Signal] = []

    async def send(self, signal: Signal) -> bool:
        self.sent.append(signal)
        return True


def test_feishu_payload_and_sign() -> None:
    notifier = FeishuWebhookNotifier("https://open.feishu.cn/open-apis/bot/v2/hook/test", secret="my-secret")
    sig = Signal(
        signal_id="s1",
        strategy="ema_cross",
        symbol="600519.SH",
        market=Market.CN,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=1472.36,
        timestamp=datetime(2026, 11, 27, 6, 30, tzinfo=timezone.utc),
        reason="金叉",
        indicators={"ema_9": 1473.0},
    )
    payload = notifier.build_payload(sig, now_ts=1700000000)
    assert payload["msg_type"] == "interactive"
    assert payload["timestamp"] == "1700000000"
    assert payload["sign"] == compute_feishu_sign("my-secret", 1700000000)


async def test_dispatcher_cooldown_and_audit_log(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    mem = MemoryNotifier()
    disp = SignalDispatcher([mem], state_db=db, cooldown_seconds=300)

    sig1 = Signal(
        signal_id="s-1",
        strategy="ema",
        symbol="700.HK",
        market=Market.HK,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=352.0,
        timestamp=datetime.now(timezone.utc),
        reason="first",
    )
    sig2 = sig1.model_copy(update={"signal_id": "s-2", "reason": "duplicate within cooldown"})

    r1 = await disp.dispatch(sig1)
    r2 = await disp.dispatch(sig2)
    assert r1 == {"memory": True}
    assert r2 == {"_skipped_cooldown": True}
    assert len(mem.sent) == 1


@dataclass
class _FakeCandle:
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    turnover: Decimal
    trade_session: str = "Intraday"


class _FakeQuoteCtx:
    def __init__(self, candles: list[_FakeCandle]) -> None:
        self.candles = candles
        self.calls = 0

    async def history_candlesticks_by_offset(
        self, symbol, period, adjust_type, forward, count, time, trade_sessions
    ):
        self.calls += 1
        if time is None:
            return self.candles[-count:]
        tz = MARKET_TIMEZONES[Market.from_symbol(symbol)]
        cutoff = time.replace(tzinfo=tz).astimezone(timezone.utc)
        older = [c for c in self.candles if c.timestamp <= cutoff]
        return older[-count:]


async def test_history_syncer_cache_hit_skips_api(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    now = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
    fake_candles = [
        _FakeCandle(
            timestamp=now - timedelta(minutes=i),
            open=Decimal("100.0"),
            high=Decimal("101.0"),
            low=Decimal("99.0"),
            close=Decimal("100.5"),
            volume=50,
            turnover=Decimal("502500.0"),
        )
        for i in range(9, -1, -1)
    ]
    fake_ctx = _FakeQuoteCtx(fake_candles)
    syncer = HistorySyncer(
        quote_ctx=fake_ctx,  # type: ignore[arg-type]
        store=store,
        state_db=db,
        quota_budget=380,
        limiter=AsyncSlidingWindowLimiter(100, 1.0),
    )

    # 1st sync: pulls from fake API & caches locally
    rep1 = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=now - timedelta(minutes=10),
        end_dt=now,
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep1.cache_hit_only is False
    assert rep1.fetched_bars == 10
    assert rep1.api_calls == 1
    assert rep1.new_quota_consumed is True

    # 2nd sync on exact same historical range: 100% cache hit, 0 API calls!
    rep2 = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=now - timedelta(minutes=10),
        end_dt=now,
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep2.cache_hit_only is True
    assert rep2.api_calls == 0
    assert rep2.total_cached_bars == 10
    assert fake_ctx.calls == 1


async def test_history_syncer_reprobes_floor_after_tier_upgrade(tmp_path: Path) -> None:
    """When account upgrades 3yr -> 8yr (>12h after previous floor check), syncer extends head without re-fetching tail."""
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    now = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
    recent_start = now - timedelta(days=365 * 3)
    older_start = now - timedelta(days=365 * 8)

    recent_candles = [
        _FakeCandle(
            timestamp=recent_start + timedelta(minutes=i),
            open=Decimal("100.0"),
            high=Decimal("101.0"),
            low=Decimal("99.0"),
            close=Decimal("100.5"),
            volume=50,
            turnover=Decimal("502500.0"),
        )
        for i in range(5)
    ]
    older_candles = [
        _FakeCandle(
            timestamp=older_start + timedelta(minutes=i),
            open=Decimal("80.0"),
            high=Decimal("81.0"),
            low=Decimal("79.0"),
            close=Decimal("80.5"),
            volume=40,
            turnover=Decimal("322000.0"),
        )
        for i in range(5)
    ]
    # Seed 3yr cache with recorded floor date
    fake_ctx = _FakeQuoteCtx(older_candles + recent_candles)
    syncer = HistorySyncer(
        quote_ctx=fake_ctx,  # type: ignore[arg-type]
        store=store,
        state_db=db,
        quota_budget=380,
        limiter=AsyncSlidingWindowLimiter(100, 1.0),
    )
    # Use sync_symbol for recent range, then stamp a 3yr floor date
    await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=recent_start,
        end_dt=recent_start + timedelta(minutes=5),
        session=TradeSessionFilter.INTRADAY,
    )
    db.upsert_sync_coverage(
        symbol="600519.SH",
        period="1m",
        session="intraday",
        earliest_ts=recent_start,
        latest_ts=recent_start + timedelta(minutes=4),
        bar_count=5,
        history_floor_date=recent_start.strftime("%Y-%m-%d"),
    )
    calls_before = fake_ctx.calls

    # Within 12h of floor confirmation: requesting 8yr stays cache-hit (0 API calls)
    rep_recent = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=older_start,
        end_dt=recent_start + timedelta(minutes=4),
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep_recent.cache_hit_only is True
    assert rep_recent.api_calls == 0

    # Simulate >12h later (e.g. next trading day after upgrading to 80k HKD tier)
    stale_updated = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with db._connect() as conn:  # noqa: SLF001
        conn.execute(
            "UPDATE sync_coverage SET updated_at = ? WHERE symbol = '600519.SH'",
            (stale_updated,),
        )

    rep_upgraded = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=older_start,
        end_dt=recent_start + timedelta(minutes=4),
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep_upgraded.cache_hit_only is False
    assert rep_upgraded.fetched_bars == 5
    assert rep_upgraded.total_cached_bars == 10
    assert fake_ctx.calls == calls_before + 1
