"""Unit tests for US 23/5 trading adaptations across core, storage, integrity, strategy, backtest, execution, live, and ops."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.market_rules import get_market_rule
from cairn.backtest.metrics import EquityPoint, compute_metrics
from cairn.broker.auth import resolve_effective_quote
from cairn.core.models import (
    AdjustMode,
    Bar,
    CorpAction,
    ExecutionMode,
    Market,
    OrderIntent,
    Period,
    Signal,
    SignalSide,
    TradeSessionFilter,
    classify_us_session,
    is_us_maintenance_window,
    normalize_bar_session,
    resolve_trading_date,
    resolve_trading_date_str,
)
from cairn.data.integrity import detect_symbol_intraday_gaps, scan_store_1m_gaps
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OrderManager, _round_limit_price
from cairn.execution.risk import RiskConfig, RiskManager
from cairn.live.quote_hub import QuoteHub
from cairn.notify.cards import QuoteSnapshot, build_quote_card
from cairn.notify.dispatcher import SignalDispatcher
from cairn.strategy.base import BaseStrategy, StrategyContext
from cairn.strategy.builtins.ema_cross import EmaCrossStrategy
from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy
from cairn.strategy.builtins.orb_breakout import OrbBreakoutStrategy
from cairn.strategy.builtins.vwap_reversion import VwapReversionStrategy

ET = ZoneInfo("America/New_York")


def _et_utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ET).astimezone(timezone.utc)


def _us_bar(
    ts_utc: datetime,
    price: float,
    *,
    session: str = "Intraday",
    period: Period = Period.MIN_1,
    volume: int = 1000,
    symbol: str = "AAPL.US",
    open_p: float | None = None,
    high_p: float | None = None,
    low_p: float | None = None,
) -> Bar:
    o = price if open_p is None else open_p
    h = max(o, price) if high_p is None else high_p
    l = min(o, price) if low_p is None else low_p
    return Bar(
        symbol=symbol,
        market=Market.US,
        period=period,
        timestamp=ts_utc,
        open=o,
        high=h,
        low=l,
        close=price,
        volume=volume,
        raw_volume=volume,
        turnover=price * volume,
        session=session,
    )


def test_us_23_5_session_classification_and_trading_date_rollover() -> None:
    # Sunday 2026-12-06 20:30 ET -> still weekend closure (Maintenance)
    sun_2030 = _et_utc(2026, 12, 6, 20, 30)
    assert classify_us_session(sun_2030) == "Maintenance"
    assert is_us_maintenance_window(sun_2030) is True

    # Sunday 2026-12-06 21:00 ET -> Overnight open, belongs to Monday 2026-12-07 trading date
    sun_2100 = _et_utc(2026, 12, 6, 21, 0)
    assert classify_us_session(sun_2100) == "Overnight"
    assert is_us_maintenance_window(sun_2100) is False
    assert resolve_trading_date(sun_2100, Market.US, "Overnight") == date(2026, 12, 7)

    # Monday 2026-12-07 02:30 ET -> Overnight, same Monday trading date
    mon_0230 = _et_utc(2026, 12, 7, 2, 30)
    assert classify_us_session(mon_0230) == "Overnight"
    assert resolve_trading_date(mon_0230, Market.US, "Overnight") == date(2026, 12, 7)

    # Pre / Intraday / Post / Daily Maintenance
    assert classify_us_session(_et_utc(2026, 12, 7, 5, 0)) == "Pre"
    assert classify_us_session(_et_utc(2026, 12, 7, 10, 0)) == "Intraday"
    assert classify_us_session(_et_utc(2026, 12, 7, 17, 30)) == "Post"
    assert classify_us_session(_et_utc(2026, 12, 7, 20, 15)) == "Maintenance"
    assert is_us_maintenance_window(_et_utc(2026, 12, 7, 20, 15)) is True

    # Monday 21:05 ET rolls to Tuesday 2026-12-08
    assert resolve_trading_date_str(_et_utc(2026, 12, 7, 21, 5), Market.US) == "2026-12-08"
    # Legacy 20:10 ET Overnight-tagged bar also rolls to next day
    assert resolve_trading_date_str(_et_utc(2026, 12, 7, 20, 10), Market.US, "Overnight") == "2026-12-08"
    # Session tag normalizer
    assert normalize_bar_session("TradeSession.Overnight") == "Overnight"
    assert normalize_bar_session("pre_market") == "Pre"


def test_forward_adjust_respects_us_overnight_ex_date_rollover(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # Stock splits 2-for-1 on Monday 2026-12-07.
    # Friday 2026-12-04 post-market trades at pre-split $200.
    # Sunday 2026-12-06 21:00 ET (Monday's overnight session) already trades at post-split $100!
    bars = [
        _us_bar(_et_utc(2026, 12, 4, 15, 59), 200.0, session="Intraday"),
        _us_bar(_et_utc(2026, 12, 4, 19, 30), 200.0, session="Post"),
        _us_bar(_et_utc(2026, 12, 6, 21, 0), 100.0, session="Overnight"),
        _us_bar(_et_utc(2026, 12, 7, 9, 30), 101.0, session="Intraday"),
    ]
    store.save_bars(bars, session=TradeSessionFilter.ALL)
    db.upsert_corp_actions([CorpAction(symbol="AAPL.US", ex_date="2026-12-07", split_ratio=2.0)])

    adj = store.load_bars("AAPL.US", Period.MIN_1, session=TradeSessionFilter.ALL, adjust=AdjustMode.FORWARD)
    assert len(adj) == 4
    # Friday bars adjusted 200 -> 100; Sunday 21:00 ET (Monday trade date) NOT double-adjusted!
    assert adj[0].close == pytest.approx(100.0)
    assert adj[1].close == pytest.approx(100.0)
    assert adj[2].close == pytest.approx(100.0)
    assert adj[3].close == pytest.approx(101.0)


def test_integrity_isolates_us_all_from_intraday_and_ignores_sparse_overnight(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # Construct full Monday 2026-12-07 RTH (09:30..15:59) for two symbols:
    # - NVDA.US (`session=all`): also has Sunday 21:00 ET overnight bars (sparse!) and Monday post-market
    # - MSFT.US (`session=intraday`): RTH only
    rth_bars_nvda = [_us_bar(_et_utc(2026, 12, 7, 9 + (30 + i) // 60, (30 + i) % 60), 140.0, symbol="NVDA.US") for i in range(390)]
    ext_bars_nvda = [
        _us_bar(_et_utc(2026, 12, 6, 21, 0), 139.0, session="Overnight", symbol="NVDA.US"),
        _us_bar(_et_utc(2026, 12, 6, 22, 15), 139.5, session="Overnight", symbol="NVDA.US"),
        _us_bar(_et_utc(2026, 12, 7, 17, 10), 141.0, session="Post", symbol="NVDA.US"),
    ]
    rth_bars_msft = [_us_bar(_et_utc(2026, 12, 7, 9 + (30 + i) // 60, (30 + i) % 60), 420.0, symbol="MSFT.US") for i in range(390)]

    store.save_bars(ext_bars_nvda + rth_bars_nvda, session=TradeSessionFilter.ALL)
    store.save_bars(rth_bars_msft, session=TradeSessionFilter.INTRADAY)

    # Evaluate right after Monday 20:15 ET (both RTH and extended day closed)
    scan_now = _et_utc(2026, 12, 7, 20, 15)
    report = scan_store_1m_gaps(
        store,
        [
            ("NVDA.US", Market.US, TradeSessionFilter.ALL),
            ("MSFT.US", Market.US, TradeSessionFilter.INTRADAY),
        ],
        lookback_days=7,
        now_utc=scan_now,
    )
    assert report["total_gaps"] == 0

    # Also verify that during Monday 18:00 ET (post-market still running), `session=all` is not scanned as closed yet
    mid_post_gaps = detect_symbol_intraday_gaps(
        symbol="NVDA.US",
        market=Market.US,
        timestamps_utc=[b.timestamp for b in ext_bars_nvda[:2] + rth_bars_nvda[:100]],
        session=TradeSessionFilter.ALL,
        now_utc=_et_utc(2026, 12, 7, 18, 0),
    )
    assert mid_post_gaps == []


def test_strategies_handle_us_23_5_sessions_safely() -> None:
    # 1) ORB ignores 00:00 ET overnight bars and locks strictly onto 09:30 ET RTH open
    orb = OrbBreakoutStrategy(name="orb_test", params={"opening_minutes": 2, "vol_multiplier": 1.0})
    ctx = StrategyContext(max_history=200)
    overnight_bars = [
        _us_bar(_et_utc(2026, 12, 7, 0, 0), 100.0, session="Overnight", volume=50),
        _us_bar(_et_utc(2026, 12, 7, 0, 1), 105.0, session="Overnight", volume=50),
        _us_bar(_et_utc(2026, 12, 7, 0, 2), 120.0, session="Overnight", volume=500),
    ]
    for b in overnight_bars:
        ctx.push_bar(b)
        assert orb.accepts_bar_session(b) is False
        assert orb.on_bar(b, ctx) == []

    rth_1 = _us_bar(_et_utc(2026, 12, 7, 9, 30), 110.0, high_p=111.0, low_p=109.0, session="Intraday", volume=1000)
    rth_2 = _us_bar(_et_utc(2026, 12, 7, 9, 31), 110.5, high_p=112.0, low_p=110.0, session="Intraday", volume=1000)
    rth_3 = _us_bar(_et_utc(2026, 12, 7, 9, 32), 113.0, high_p=113.5, low_p=110.5, session="Intraday", volume=2000)
    for b in (rth_1, rth_2):
        ctx.push_bar(b)
        assert orb.on_bar(b, ctx) == []
    ctx.push_bar(rth_3)
    sigs = orb.on_bar(rth_3, ctx)
    assert len(sigs) == 1 and sigs[0].side == SignalSide.BUY
    assert sigs[0].indicators["orb_high"] == pytest.approx(112.0)

    # 2) VWAP resets cleanly when transitioning from Pre-market into 09:30 RTH
    vwap = VwapReversionStrategy(name="vwap_test", params={"min_bars": 3})
    vctx = StrategyContext(max_history=200)
    pre_bar = _us_bar(_et_utc(2026, 12, 7, 8, 30), 50.0, session="Pre", volume=10000)
    vctx.push_bar(pre_bar)
    vwap.on_bar(pre_bar, vctx)
    rth_bar = _us_bar(_et_utc(2026, 12, 7, 9, 30), 100.0, session="Intraday", volume=1000)
    vctx.push_bar(rth_bar)
    vwap.on_bar(rth_bar, vctx)
    st = vctx.state["vwap:vwap_test:AAPL.US"]
    assert len(st["bars"]) == 1 and st["bars"][0].close == pytest.approx(100.0)

    # 3) OpenMomentumIntraday flattens if still holding when a Post-market bar arrives (half-day safety net)
    om = OpenMomentumIntradayStrategy(name="om_test", params={})
    octx = StrategyContext(max_history=200)
    octx.state["open_mom:om_test:AAPL.US"] = {
        "day": "2026-12-07",
        "day_open": 100.0,
        "entered_today": True,
        "virtual_holding": True,
        "entry_ref": 101.0,
        "open_ret": 0.01,
        "evaluated": True,
        "missed_open": False,
    }
    post_bar = _us_bar(_et_utc(2026, 12, 7, 16, 1), 102.0, session="Post")
    flattens = om.on_bar(post_bar, octx)
    assert len(flattens) == 1 and flattens[0].side == SignalSide.SELL

    # 4) Generic strategy accepts `allowed_sessions="intraday"` param override
    ema = EmaCrossStrategy(name="ema_rth", params={"allowed_sessions": "intraday"})
    assert ema.accepts_bar_session(overnight_bars[0]) is False
    assert ema.accepts_bar_session(rth_1) is True


def test_backtest_session_slippage_zero_vol_deferral_and_trading_day_metrics() -> None:
    us_rule = get_market_rule(Market.US, "AAPL.US", slippage_bps=2.0)
    assert us_rule.effective_slippage_bps("Intraday") == pytest.approx(2.0)
    assert us_rule.effective_slippage_bps("Pre") >= 10.0
    assert us_rule.effective_slippage_bps("Post") >= 10.0
    assert us_rule.effective_slippage_bps("Overnight") >= 25.0

    # Zero slippage stays zero across all sessions
    zero_rule = get_market_rule(Market.US, "AAPL.US", slippage_bps=0.0)
    assert zero_rule.effective_slippage_bps("Overnight") == 0.0

    # Zero-volume overnight bar defers pending fill to next traded bar
    class _BuyFirstBar(BaseStrategy):
        def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
            if len(ctx.history(bar.symbol)) == 1:
                return [self.make_signal(bar, SignalSide.BUY, reason="buy_once")]
            return []

    bars = [
        _us_bar(_et_utc(2026, 12, 6, 21, 0), 100.0, session="Overnight", volume=500),
        _us_bar(_et_utc(2026, 12, 6, 21, 1), 101.0, session="Overnight", volume=0),
        _us_bar(_et_utc(2026, 12, 6, 21, 2), 102.0, session="Overnight", volume=300),
    ]
    res = BacktestEngine(initial_capital=10_000.0, slippage_bps=2.0).run(
        "AAPL.US", Period.MIN_1, bars, _BuyFirstBar(name="once")
    )
    assert len(res.fills) == 1
    assert res.fills[0].timestamp == bars[2].timestamp
    assert res.fills[0].price > 102.0 * 1.002  # >= 25 bps overnight slippage

    # Metrics aggregate Sunday 21:00 ET + Monday 15:59 ET into a single Monday trading day
    eq_curve = [
        EquityPoint(timestamp=_et_utc(2026, 12, 6, 21, 0), equity=10_000.0, benchmark_equity=10_000.0, drawdown_pct=0.0),
        EquityPoint(timestamp=_et_utc(2026, 12, 7, 15, 59), equity=10_200.0, benchmark_equity=10_100.0, drawdown_pct=0.0),
    ]
    m = compute_metrics(
        symbol="AAPL.US",
        market=Market.US,
        period=Period.MIN_1,
        strategy_name="test",
        initial_capital=10_000.0,
        equity_curve=eq_curve,
        fills=[],
        rejected_orders=0,
    )
    assert len(m.daily_returns) == 1
    assert m.daily_returns[0].date == "2026-12-07"


def test_risk_manager_daily_reset_overnight_cap_and_maintenance_block() -> None:
    rm = RiskManager(
        RiskConfig(
            max_order_notional=10_000.0,
            max_overnight_order_notional=3_000.0,
            max_orders_per_day=1,
        )
    )
    mon_day = _et_utc(2026, 12, 7, 10, 0)
    tue_overnight = _et_utc(2026, 12, 7, 21, 15)  # Rolls to Tue 2026-12-08!
    mon_maint = _et_utc(2026, 12, 7, 20, 30)

    rth_intent = OrderIntent(
        client_request_id="r1",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=10,
        price=200.0,
        order_type="LO",
        outside_rth="RTH_ONLY",
    )
    on_intent_small = OrderIntent(
        client_request_id="r2",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=10,
        price=200.0,
        order_type="LO",
        outside_rth="OVERNIGHT",
    )
    # Overnight order during Monday 20:30 ET maintenance window -> blocked by maintenance guardrail
    maint_res = rm.check(on_intent_small, now_utc=mon_maint)
    assert maint_res.approved is False
    assert "维护" in maint_res.reason

    assert rm.check(rth_intent, now_utc=mon_day).approved is True
    rm.record_order_submitted(market=Market.US, now_utc=mon_day)
    # Same Monday trading day -> blocked by max_orders_per_day=1
    assert rm.check(rth_intent, now_utc=mon_day).approved is False

    # At Monday 21:15 ET (Tuesday trading date): daily counter auto-resets!
    assert rm.check(on_intent_small, now_utc=tue_overnight).approved is True

    # Overnight order exceeding $3,000 overnight cap -> blocked even though < $10,000 RTH cap
    on_intent_big = OrderIntent(
        client_request_id="r3",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=25,
        price=200.0,
        order_type="LO",
        outside_rth="OVERNIGHT",
    )
    big_res = rm.check(on_intent_big, now_utc=tue_overnight)
    assert big_res.approved is False
    assert "夜盘" in big_res.reason

    # Extended limit price buffer is ±0.5% vs RTH ±0.3%
    assert _round_limit_price(Market.US, 100.0, SignalSide.BUY, outside_rth="RTH_ONLY") == pytest.approx(100.30)
    assert _round_limit_price(Market.US, 100.0, SignalSide.BUY, outside_rth="OVERNIGHT") == pytest.approx(100.50)


def test_resolve_effective_quote_and_quote_card_extended_session() -> None:
    reg_ts = _et_utc(2026, 12, 7, 16, 0)
    on_ts = _et_utc(2026, 12, 7, 21, 30)
    mock_quote = SimpleNamespace(
        symbol="NVDA.US",
        last_done=140.0,
        prev_close=138.0,
        open=139.0,
        high=141.0,
        low=138.5,
        volume=50_000_000,
        turnover=7_000_000_000.0,
        timestamp=reg_ts,
        pre_market_quote=None,
        post_market_quote=SimpleNamespace(last_done=140.5, prev_close=140.0, timestamp=_et_utc(2026, 12, 7, 19, 55)),
        overnight_quote=SimpleNamespace(last_done=142.8, prev_close=140.0, timestamp=on_ts),
    )
    ext = resolve_effective_quote(mock_quote)
    assert ext["active_session"] == "Overnight"
    assert ext["effective_price"] == pytest.approx(142.8)
    assert ext["extended_session"] == "Overnight"

    snap = QuoteSnapshot(
        symbol="NVDA.US",
        market=Market.US,
        last_done=140.0,
        prev_close=138.0,
        open=139.0,
        high=141.0,
        low=138.5,
        volume=50_000_000,
        turnover=7_000_000_000.0,
        timestamp_str=str(reg_ts),
        extended_price=ext["extended_price"],
        extended_prev_close=ext["extended_prev_close"],
        extended_session=ext["extended_session"],
        extended_timestamp_str=ext["extended_timestamp_str"],
    )
    assert snap.extended_change_pct == pytest.approx(2.0)
    card = build_quote_card(snap)
    card_text = str(card)
    assert "夜盘 23h" in card_text
    assert "142.800" in card_text


@pytest.mark.asyncio
async def test_quote_hub_us_23h_buffer_and_maintenance_watchdog(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    dispatcher = SignalDispatcher(notifiers=[], state_db=db)
    orb = OrbBreakoutStrategy(name="orb_live")

    hub = QuoteHub(
        sdk_config=SimpleNamespace(),  # type: ignore[arg-type]
        store=store,
        dispatcher=dispatcher,
        strategies=[(orb, Period.MIN_1, ["AAPL.US"])],
        symbol_sessions={"AAPL.US": TradeSessionFilter.ALL},
        warmup_bars=200,
    )
    # 23/5 US `session=all` auto-expands ring buffer to >= 1,500 bars
    assert hub.ctx.max_history >= 1500

    # Watchdog skips polling during 20:00-21:00 ET maintenance window
    class _FakeQuoteCtx:
        def __init__(self) -> None:
            self.calls = 0

        async def candlesticks(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            self.calls += 1
            return []

    fake_ctx = _FakeQuoteCtx()
    n_maint = await hub._poll_us_extended_once(
        fake_ctx,  # type: ignore[arg-type]
        [("AAPL.US", Period.MIN_1, TradeSessionFilter.ALL)],
        now_utc=_et_utc(2026, 12, 7, 20, 30),
        mono_now=1000.0,
    )
    assert n_maint == 0 and fake_ctx.calls == 0

    # After maintenance resumes at 21:05 ET, silent stream triggers backfill probe
    await hub._poll_us_extended_once(
        fake_ctx,  # type: ignore[arg-type]
        [("AAPL.US", Period.MIN_1, TradeSessionFilter.ALL)],
        now_utc=_et_utc(2026, 12, 7, 21, 5),
        mono_now=1000.0,
    )
    assert fake_ctx.calls == 1
