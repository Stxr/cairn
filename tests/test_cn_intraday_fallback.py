"""Offline unit tests for CN intraday dual-source alignment, circuit breaker, and QuoteHub smart fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from cairn.core.models import Bar, Market, Period, Signal, TradeSessionFilter
from cairn.data.cn_intraday_feed import (
    CnIntradayFeed,
    parse_eastmoney_intraday_rows,
    parse_tencent_intraday_rows,
    to_eastmoney_secid,
    to_tencent_code,
)
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.live.quote_hub import (
    QuoteHub,
    extract_closed_bars,
    is_cn_active_session_for_delay_probe,
    is_cn_intraday_poll_window,
    is_lb_bars_delayed,
)
from cairn.notify.dispatcher import SignalDispatcher
from cairn.strategy.base import BaseStrategy, StrategyContext

SH = ZoneInfo("Asia/Shanghai")


def _sh_utc(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=SH).astimezone(timezone.utc)


def _make_bar(sym: str, ts_utc: datetime, close: float, period: Period = Period.MIN_1, raw_vol: int = 100) -> Bar:
    return Bar(
        symbol=sym,
        market=Market.CN,
        period=period,
        timestamp=ts_utc,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=raw_vol * 100,
        raw_volume=raw_vol,
        turnover=close * raw_vol * 100,
        session="Intraday",
    )


def _make_lb_candle(ts_utc: datetime, close: float, raw_vol: int = 100) -> SimpleNamespace:
    # Longbridge SDK returns naive local-timezone datetime; convert via local tz
    local_naive = ts_utc.astimezone().replace(tzinfo=None)
    return SimpleNamespace(
        timestamp=local_naive,
        open=Decimal(str(close)),
        high=Decimal(str(close)),
        low=Decimal(str(close)),
        close=Decimal(str(close)),
        volume=raw_vol,
        turnover=Decimal(str(close * raw_vol * 100)),
    )


class _RecordingStrategy(BaseStrategy):
    def __init__(self) -> None:
        super().__init__(name="recorder")
        self.seen: list[Bar] = []

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        self.seen.append(bar)
        return []


def test_symbol_code_mapping() -> None:
    assert to_eastmoney_secid("600519.SH") == "1.600519"
    assert to_eastmoney_secid("301588.SZ") == "0.301588"
    assert to_eastmoney_secid("399006.SZ") == "0.399006"
    assert to_tencent_code("600519.SH") == "sh600519"
    assert to_tencent_code("301588.SZ") == "sz301588"
    with pytest.raises(ValueError):
        to_eastmoney_secid("700.HK")
    with pytest.raises(ValueError):
        to_tencent_code("NVDA.US")


def test_eastmoney_and_tencent_alignment_matches_longbridge_bar_open_convention() -> None:
    # Eastmoney & Tencent label [10:44, 10:45) bar as 10:45; Cairn/LB labels it as 10:44
    em_rows = [
        "2026-11-30 10:45,1466.00,1466.16,1466.16,1466.00,96,14073990.00",
        "2026-11-30 10:46,1466.16,1466.91,1467.78,1466.16,67,9825744.00",
    ]
    tx_rows = [
        ["202611301045", "1466.00", "1466.16", "1466.16", "1466.00", "96.00", {}, "0.08"],
        ["202611301046", "1466.16", "1466.91", "1467.78", "1466.16", "67.00", {}, "0.05"],
    ]

    em_bars = parse_eastmoney_intraday_rows(em_rows, "600519.SH", Period.MIN_1)
    tx_bars = parse_tencent_intraday_rows(tx_rows, "600519.SH", Period.MIN_1)

    assert len(em_bars) == 2
    assert len(tx_bars) == 2
    assert em_bars[0].timestamp == _sh_utc(2026, 11, 30, 10, 44)
    assert tx_bars[0].timestamp == _sh_utc(2026, 11, 30, 10, 44)
    assert em_bars[0].open == 1466.00
    assert em_bars[0].high == 1466.16
    assert em_bars[0].low == 1466.00
    assert em_bars[0].close == 1466.16
    assert em_bars[0].raw_volume == 96
    assert em_bars[0].volume == 9600
    assert em_bars[0].turnover == pytest.approx(14073990.00)
    assert tx_bars[0].raw_volume == 96
    assert tx_bars[0].volume == 9600

    # 5m bar labeled 10:45 covers [10:40, 10:45) -> bar-open 10:40
    em_5m = parse_eastmoney_intraday_rows(
        ["2026-11-30 10:45,1470.05,1466.16,1470.06,1466.00,564,82700000.00"],
        "600519.SH",
        Period.MIN_5,
    )
    assert em_5m[0].timestamp == _sh_utc(2026, 11, 30, 10, 40)

    # Index symbol on Tencent must NOT multiply index points by shares into fake turnover
    tx_idx = parse_tencent_intraday_rows(
        [["202611301052", "2437.34", "2439.34", "2439.53", "2437.34", "925906.00", {}, "1.61"]],
        "399006.SZ",
        Period.MIN_1,
    )
    assert tx_idx[0].timestamp == _sh_utc(2026, 11, 30, 10, 51)
    assert tx_idx[0].volume == 92590600
    assert tx_idx[0].turnover == 0.0


def test_poll_windows_and_delay_detection() -> None:
    # Monday 2026-11-30
    assert is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 9, 31))
    assert is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 11, 45))
    assert not is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 12, 15))
    assert is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 13, 1))
    assert is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 15, 15))
    assert not is_cn_intraday_poll_window(_sh_utc(2026, 11, 30, 15, 25))
    # Saturday
    assert not is_cn_intraday_poll_window(_sh_utc(2026, 11, 28, 10, 30))

    assert is_cn_active_session_for_delay_probe(_sh_utc(2026, 11, 30, 10, 45))
    assert not is_cn_active_session_for_delay_probe(_sh_utc(2026, 11, 30, 9, 32))
    assert not is_cn_active_session_for_delay_probe(_sh_utc(2026, 11, 30, 11, 35))

    now = _sh_utc(2026, 11, 30, 10, 57, 5)
    rt_bars = [_make_bar("600519.SH", _sh_utc(2026, 11, 30, 10, 56), 1465.0)]
    delayed_bars = [_make_bar("301588.SZ", _sh_utc(2026, 11, 30, 10, 42), 18.17)]
    holiday_bars = [_make_bar("301588.SZ", _sh_utc(2026, 11, 27, 14, 59), 18.00)]

    assert not is_lb_bars_delayed(rt_bars, Period.MIN_1, now)
    assert is_lb_bars_delayed(delayed_bars, Period.MIN_1, now)
    assert not is_lb_bars_delayed(holiday_bars, Period.MIN_1, now)


def test_extract_closed_bars_realtime_and_delayed() -> None:
    # Real-time at 10:44:40 -> 10:44 is forming, 10:43 is closed
    now_rt = _sh_utc(2026, 11, 30, 10, 44, 40)
    rt_bars = [
        _make_bar("600519.SH", _sh_utc(2026, 11, 30, 10, 43), 1466.0),
        _make_bar("600519.SH", _sh_utc(2026, 11, 30, 10, 44), 1466.5),
    ]
    closed_rt = extract_closed_bars(rt_bars, Period.MIN_1, now_rt)
    assert [b.timestamp for b in closed_rt] == [_sh_utc(2026, 11, 30, 10, 43)]

    # Session end at 11:30:05 -> 11:29 is closed even as trailing bar
    now_close = _sh_utc(2026, 11, 30, 11, 30, 5)
    close_bars = [_make_bar("600519.SH", _sh_utc(2026, 11, 30, 11, 29), 1466.0)]
    assert len(extract_closed_bars(close_bars, Period.MIN_1, now_close)) == 1

    # 15m delayed feed at 10:44:40 -> 10:29 is still forming in delayed clock, 10:28 is closed
    delayed = [
        _make_bar("301588.SZ", _sh_utc(2026, 11, 30, 10, 28), 18.2),
        _make_bar("301588.SZ", _sh_utc(2026, 11, 30, 10, 29), 18.3),
    ]
    closed_del = extract_closed_bars(delayed, Period.MIN_1, now_rt)
    assert [b.timestamp for b in closed_del] == [_sh_utc(2026, 11, 30, 10, 28)]

    # 15m delayed session end at 11:45:05 -> 11:29 is closed
    now_del_close = _sh_utc(2026, 11, 30, 11, 45, 5)
    del_end = [_make_bar("301588.SZ", _sh_utc(2026, 11, 30, 11, 29), 18.5)]
    assert len(extract_closed_bars(del_end, Period.MIN_1, now_del_close)) == 1


@pytest.mark.asyncio
async def test_cn_intraday_feed_failover_circuit_breaker_and_rotation() -> None:
    calls: list[str] = []
    em_should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        if "eastmoney" in str(request.url):
            calls.append("eastmoney")
            if em_should_fail:
                raise httpx.ConnectError("simulated remote disconnect")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "klines": [
                            "2026-11-30 10:45,18.20,18.25,18.26,18.19,50,91000.00",
                        ]
                    }
                },
            )
        calls.append("tencent")
        return httpx.Response(
            200,
            json={
                "data": {
                    "sz301588": {
                        "m1": [
                            ["202611301045", "18.20", "18.25", "18.26", "18.19", "50.00", {}, "0.68"]
                        ]
                    }
                }
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    feed = CnIntradayFeed(
        failure_threshold=2,
        cooldown_seconds=600.0,
        min_interval_range=(0.0, 0.0),
        http_client=client,
    )
    try:
        # 1st & 2nd calls: Eastmoney fails -> failover to Tencent; 2nd failure opens EM circuit
        p1, b1 = await feed.fetch_bars("301588.SZ", Period.MIN_1)
        p2, _ = await feed.fetch_bars("301588.SZ", Period.MIN_1)
        assert p1 == "tencent" and p2 == "tencent"
        assert b1[0].timestamp == _sh_utc(2026, 11, 30, 10, 44)
        assert not feed.is_available("eastmoney")

        # 3rd call: Eastmoney skipped directly because circuit is open
        calls.clear()
        p3, _ = await feed.fetch_bars("301588.SZ", Period.MIN_1)
        assert p3 == "tencent"
        assert calls == ["tencent"]

        # Reset circuit & verify round-robin rotation across both providers
        em_should_fail = False
        feed.record_success("eastmoney")
        calls.clear()
        r1, _ = await feed.fetch_bars("301588.SZ", Period.MIN_1, rotate_providers=True)
        r2, _ = await feed.fetch_bars("301588.SZ", Period.MIN_1, rotate_providers=True)
        assert {r1, r2} == {"eastmoney", "tencent"}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_quotehub_smart_routing_dedup_and_ws_yield(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path / "cache", db)
    strat = _RecordingStrategy()
    dispatcher = SignalDispatcher(notifiers=[], state_db=db)

    class FakeQuoteCtx:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def candlesticks(self, symbol: str, period: Any, count: int, adjust: Any, sess: Any) -> list[Any]:
            self.calls.append(symbol)
            if symbol == "600519.SH":
                return [
                    _make_lb_candle(_sh_utc(2026, 11, 30, 10, 55), 1465.0, 80),
                    _make_lb_candle(_sh_utc(2026, 11, 30, 10, 56), 1466.0, 90),
                    _make_lb_candle(_sh_utc(2026, 11, 30, 10, 57), 1466.5, 10),  # forming
                ]
            # 301588.SZ: 15-min delayed on Longbridge
            return [
                _make_lb_candle(_sh_utc(2026, 11, 30, 10, 41), 18.10, 50),
                _make_lb_candle(_sh_utc(2026, 11, 30, 10, 42), 18.17, 60),
            ]

    class FakeCnFeed(CnIntradayFeed):
        def __init__(self) -> None:
            super().__init__(min_interval_range=(0.0, 0.0))
            self.fetched: list[str] = []

        async def fetch_bars(
            self,
            symbol: str,
            period: Period,
            *,
            limit: int = 8,
            rotate_providers: bool = False,
        ) -> tuple[str, list[Bar]]:
            self.fetched.append(symbol)
            return (
                "eastmoney",
                [
                    _make_bar(symbol, _sh_utc(2026, 11, 30, 10, 55), 18.40, period, 100),
                    _make_bar(symbol, _sh_utc(2026, 11, 30, 10, 56), 18.45, period, 120),
                    _make_bar(symbol, _sh_utc(2026, 11, 30, 10, 57), 18.48, period, 20),  # forming
                ],
            )

    fake_ctx = FakeQuoteCtx()
    fake_feed = FakeCnFeed()
    events: list[dict[str, Any]] = []
    hub = QuoteHub(
        sdk_config=SimpleNamespace(),  # type: ignore[arg-type]
        store=store,
        dispatcher=dispatcher,
        strategies=[(strat, Period.MIN_1, ["600519.SH", "301588.SZ"])],
        symbol_sessions={"600519.SH": TradeSessionFilter.INTRADAY, "301588.SZ": TradeSessionFilter.INTRADAY},
        on_event=events.append,
        cn_poll_pacing_seconds=0.0,
        cn_intraday_feed=fake_feed,
    )
    # Seed warmup watermark at 10:55 so only 10:56 is new
    hub._last_emitted_ts[("600519.SH", Period.MIN_1)] = _sh_utc(2026, 11, 30, 10, 55)
    hub._last_emitted_ts[("301588.SZ", Period.MIN_1)] = _sh_utc(2026, 11, 30, 10, 55)

    now = _sh_utc(2026, 11, 30, 10, 57, 5)
    subs = [
        ("600519.SH", Period.MIN_1, TradeSessionFilter.INTRADAY),
        ("301588.SZ", Period.MIN_1, TradeSessionFilter.INTRADAY),
    ]
    emitted = await hub._poll_cn_bars_once(fake_ctx, subs, now_utc=now, mono_now=1000.0)  # type: ignore[arg-type]

    assert emitted == 2
    assert hub.bars_received == 2
    assert hub.polled_bars_received == 2
    # 600519.SH stayed on LB (0 calls to CnIntradayFeed); 301588.SZ auto-upgraded to Eastmoney!
    assert fake_feed.fetched == ["301588.SZ"]
    assert "301588.SZ" in hub._cn_lb_delayed
    assert "600519.SH" not in hub._cn_lb_delayed

    # Verify both 10:56 bars persisted cleanly to Parquet
    loaded_mt = store.load_bars("600519.SH", Period.MIN_1)
    loaded_mx = store.load_bars("301588.SZ", Period.MIN_1)
    assert [b.timestamp for b in loaded_mt] == [_sh_utc(2026, 11, 30, 10, 56)]
    assert [b.timestamp for b in loaded_mx] == [_sh_utc(2026, 11, 30, 10, 56)]
    assert loaded_mx[0].close == pytest.approx(18.45)

    # Re-polling at the same minute emits 0 (strict timestamp dedup)
    emitted_dup = await hub._poll_cn_bars_once(fake_ctx, subs, now_utc=now, mono_now=1010.0)  # type: ignore[arg-type]
    assert emitted_dup == 0

    # If WS delivers a fresh bar, poller yields completely while within silence window
    hub._last_ws_push_at[("600519.SH", Period.MIN_1)] = 1050.0
    fake_ctx.calls.clear()
    fake_feed.fetched.clear()
    await hub._poll_cn_bars_once(fake_ctx, subs, now_utc=now + timedelta(minutes=1), mono_now=1080.0)  # type: ignore[arg-type]
    assert "600519.SH" not in fake_ctx.calls
    assert fake_feed.fetched == ["301588.SZ"]

    # Off-hours (lunch break) performs 0 polls
    fake_ctx.calls.clear()
    fake_feed.fetched.clear()
    lunch = _sh_utc(2026, 11, 30, 12, 10, 5)
    assert await hub._poll_cn_bars_once(fake_ctx, subs, now_utc=lunch, mono_now=2000.0) == 0  # type: ignore[arg-type]
    assert fake_ctx.calls == [] and fake_feed.fetched == []
