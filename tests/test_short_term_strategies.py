"""Offline unit tests for mined short-term strategies, HK ETF stamp-duty exemption, and short-term factor scoring."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.grid import run_parameter_grid
from cairn.backtest.market_rules import get_market_rule
from cairn.core.models import Bar, Market, Period, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.research.rotation_scores import score_short_term_factors
from cairn.strategy import STRATEGY_REGISTRY, create_strategy, list_strategy_metadata


def _make_daily_bars(
    symbol: str,
    count: int = 90,
    *,
    overnight_drift: float = 0.015,
    intraday_pullback: float = -0.012,
    wave_amp: float = 0.08,
) -> list[Bar]:
    market = Market.from_symbol(symbol)
    start = datetime(2026, 1, 2, 5, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    px = 100.0
    for i in range(count):
        # Create alternating trend + pullback + overnight-vs-intraday divergence cycles
        phase = math.sin(i / 6.0)
        on_r = overnight_drift if (i % 7 in (0, 1, 2, 3, 4)) else -0.005
        id_r = intraday_pullback if (i % 7 in (0, 1, 2, 3)) else 0.035
        op = max(1.0, px * (1.0 + on_r + 0.01 * phase))
        cl = max(1.0, op * (1.0 + id_r + wave_amp * 0.12 * math.cos(i / 4.0)))
        hi = max(op, cl) * 1.015
        lo = min(op, cl) * 0.985
        bars.append(
            Bar(
                symbol=symbol,
                market=market,
                period=Period.DAY,
                timestamp=start + timedelta(days=i),
                open=round(op, 4),
                high=round(hi, 4),
                low=round(lo, 4),
                close=round(cl, 4),
                volume=1_000_000 + (i % 5) * 100_000,
                raw_volume=1_000_000 + (i % 5) * 100_000,
                turnover=round(cl * 1_000_000, 2),
            )
        )
        px = cl
    return bars


def _make_us_intraday_1m_bars(symbol: str = "SNDK.US", days: int = 4) -> list[Bar]:
    """Generate synthetic US 1m bars (09:30-16:00 ET = 14:30-21:00 UTC in EST) with strong opening momentum."""
    bars: list[Bar] = []
    px = 100.0
    for d in range(days):
        # Start at 09:30 EST = 14:30 UTC
        day_start = datetime(2026, 1, 5 + d, 14, 30, tzinfo=timezone.utc)
        for m in range(390):  # 09:30..15:59
            # First 15m rallies +1.8%, then drifts up until close
            if m < 15:
                step = 0.0012
            elif m < 380:
                step = 0.00005
            else:
                step = 0.0
            op = px
            cl = op * (1.0 + step)
            bars.append(
                Bar(
                    symbol=symbol,
                    market=Market.US,
                    period=Period.MIN_1,
                    timestamp=day_start + timedelta(minutes=m),
                    open=round(op, 4),
                    high=round(max(op, cl) * 1.001, 4),
                    low=round(min(op, cl) * 0.999, 4),
                    close=round(cl, 4),
                    volume=50_000,
                    raw_volume=50_000,
                    turnover=round(cl * 50_000, 2),
                )
            )
            px = cl
    return bars


def test_hk_etf_and_leveraged_etp_exempt_from_stamp_duty() -> None:
    """HKEX ETFs and 2x Leveraged/Inverse ETPs (7709.HK, 7747.HK, 7226.HK, 2800.HK, 3033.HK) have 0 stamp duty."""
    for etf_sym in ("7709.HK", "7747.HK", "7226.HK", "7552.HK", "2800.HK", "3033.HK", "3401.HK", "82800.HK"):
        rule = get_market_rule(Market.HK, etf_sym)
        assert rule.buy_stamp_duty_rate == 0.0, etf_sym
        assert rule.sell_stamp_duty_rate == 0.0, etf_sym
        _, stamp_buy = rule.calc_fees(SignalSide.BUY, 1000, 20.0)
        _, stamp_sell = rule.calc_fees(SignalSide.SELL, 1000, 20.0)
        assert stamp_buy == 0.0 and stamp_sell == 0.0

    for stock_sym in ("700.HK", "981.HK", "6869.HK", "9866.HK", "9988.HK", "1810.HK", "2513.HK"):
        rule = get_market_rule(Market.HK, stock_sym)
        assert rule.buy_stamp_duty_rate == 0.001, stock_sym
        assert rule.sell_stamp_duty_rate == 0.001, stock_sym
        _, stamp_buy = rule.calc_fees(SignalSide.BUY, 100, 100.0)
        assert stamp_buy == 10.0


def test_short_term_strategies_registered_with_target_symbol_notes() -> None:
    new_keys = {
        "overnight_intraday_div",
        "trend_pullback_swing",
        "fast_trend_guard",
        "open_momentum_intraday",
    }
    assert new_keys.issubset(STRATEGY_REGISTRY)
    meta = {m["type"]: m for m in list_strategy_metadata()}
    for key in new_keys:
        assert key in meta
        assert meta[key]["category"] == "volume_price"
        assert "目标研究" in meta[key]["description"]
        assert meta[key]["supports_grid"] is True


def test_daily_short_term_strategies_backtest_and_grid() -> None:
    bars = _make_daily_bars("SNDK.US", count=95)
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=2.0)

    for stype in ("overnight_intraday_div", "trend_pullback_swing", "fast_trend_guard"):
        strat = create_strategy(stype)
        res = engine.run("SNDK.US", Period.DAY, bars, strat, record_indicators=True)
        assert res.total_trades >= 1, f"{stype} should trigger trades on synthetic swing series"
        assert res.indicator_series, f"{stype} should emit indicator snapshots for chart overlays"

    grid = run_parameter_grid(
        symbol="SNDK.US",
        period=Period.DAY,
        bars=bars,
        strategy_type="fast_trend_guard",
        base_params={},
        x_param="fast_period",
        x_values=[4, 6],
        y_param="slow_period",
        y_values=[12, 18],
        initial_capital=100_000.0,
        slippage_bps=2.0,
    )
    assert len(grid.cells) == 4


def test_open_momentum_intraday_zero_overnight_and_cn_guard() -> None:
    us_bars = _make_us_intraday_1m_bars("SNDK.US", days=3)
    strat = create_strategy(
        "open_momentum_intraday",
        params={"opening_minutes": 15, "min_open_ret_pct": 0.8, "exit_before_close_min": 5},
    )
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=1.0)
    res = engine.run("SNDK.US", Period.MIN_1, us_bars, strat)

    # Every day enters once after 15m and exits flat before close (3 round-trips = 6 fills)
    assert len(res.fills) == 6
    assert res.closed_round_trips == 3
    for i in range(0, len(res.fills), 2):
        buy_fill, sell_fill = res.fills[i], res.fills[i + 1]
        assert buy_fill.side == SignalSide.BUY
        assert sell_fill.side == SignalSide.SELL
        # Mandatory same-day exit (zero overnight holding)
        assert buy_fill.timestamp.date() == sell_fill.timestamp.date()

    # Must also emit both BUY and same-day SELL in QuoteHub SIGNAL_ONLY mode (where ctx.positions is empty)
    from cairn.strategy.base import StrategyContext

    live_ctx = StrategyContext(max_history=400)
    live_strat = create_strategy(
        "open_momentum_intraday",
        params={"opening_minutes": 15, "min_open_ret_pct": 0.8, "exit_before_close_min": 5},
    )
    live_sigs = []
    for b in us_bars[:390]:
        live_ctx.push_bar(b)
        live_sigs.extend(live_strat.on_bar(b, live_ctx))
    assert [s.side for s in live_sigs] == [SignalSide.BUY, SignalSide.SELL]

    # Must not emit signals on CN T+1 bars
    cn_bars = [b.model_copy(update={"symbol": "600519.SH", "market": Market.CN}) for b in us_bars[:390]]
    res_cn = engine.run("600519.SH", Period.MIN_1, cn_bars, create_strategy("open_momentum_intraday"))
    assert len(res_cn.fills) == 0


def test_evaluate_daily_short_term_strategy_in_macro_signal_service(tmp_path: Path) -> None:
    """D1 short-term strategies track virtual BUY/SELL state inside evaluate_macro_strategy_symbol."""
    from cairn.service.macro_signal_service import evaluate_macro_strategy_symbol

    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    bars = _make_daily_bars("SNDK.US", count=80)
    store.save_bars(bars)

    res = evaluate_macro_strategy_symbol(
        strategy_type="overnight_intraday_div",
        symbol="SNDK.US",
        store=store,
        macro_bundle={},
    )
    assert res["ok"] is True
    assert res["last_signal"] is not None
    assert res["target_weight_pct"] in (0.0, 100.0)


def test_score_short_term_factors_offline(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    configs = [
        ("SNDK.US", 0.025, -0.015),
        ("MU.US", 0.012, -0.004),
        ("GOOGL.US", 0.002, 0.002),
        ("NVDA.US", -0.010, 0.018),
    ]
    for sym, on_d, id_d in configs:
        bars = _make_daily_bars(sym, count=40, overnight_drift=on_d, intraday_pullback=id_d)
        store.save_bars(bars)

    snap = score_short_term_factors(store, market="US", top_n=2)
    assert snap.market == "US"
    assert snap.total_stocks == 4
    assert len(snap.top_stocks) == 2
    assert len(snap.bottom_stocks) == 2
    # SNDK has strongest overnight-minus-intraday divergence and should rank at the top
    assert snap.top_stocks[0].symbol == "SNDK.US"
    assert snap.to_dict()["total_stocks"] == 4


async def test_paper_order_manager_submit_signal_and_channel_guardrail(tmp_path: Path) -> None:
    """Verify submit_signal sizes US/HK orders cleanly, enforces lb_papertrading, and blocks CN."""
    from types import SimpleNamespace

    from cairn.core.models import ExecutionMode, SecurityStatic, Signal
    from cairn.execution.oms import OrderManager
    from cairn.execution.risk import RiskManager

    db = StateDatabase(tmp_path / "state.sqlite")
    db.upsert_static(
        SecurityStatic(symbol="7709.HK", market=Market.HK, name_zh="两倍海力士", lot_size=100, currency="HKD")
    )

    class _FakePaperTradeCtx:
        def __init__(self, channel: str = "lb_papertrading", positions: dict[str, int] | None = None) -> None:
            self.channel = channel
            self.positions = dict(positions or {})
            self.submitted: list[dict] = []

        async def stock_positions(self, symbols: list[str] | None = None):
            items = []
            for sym, qty in self.positions.items():
                if symbols is None or sym in symbols:
                    items.append(SimpleNamespace(symbol=sym, quantity=qty, available_quantity=qty))
            return SimpleNamespace(channels=[SimpleNamespace(account_channel=self.channel, positions=items)])

        async def submit_order(self, **kwargs):
            self.submitted.append(kwargs)
            return SimpleNamespace(order_id=f"PAPER-{len(self.submitted)}")

    # 1. US BUY ($5,000 budget @ $100 -> 49 shares @ $100.30 LO) + duplicate BUY skipped
    fake_ctx = _FakePaperTradeCtx()
    om = OrderManager(ExecutionMode.PAPER, RiskManager(), db, trade_ctx=fake_ctx)  # type: ignore[arg-type]
    us_buy = Signal(
        signal_id="s1",
        strategy="open_momentum_intraday",
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=100.0,
        timestamp=datetime(2026, 12, 2, 14, 45, tzinfo=timezone.utc),
        reason="test buy",
    )
    res_us = await om.submit_signal(us_buy)
    assert res_us["accepted"] is True
    assert res_us["order_id"] == "PAPER-1"
    assert res_us["quantity"] == 49
    assert float(fake_ctx.submitted[0]["submitted_price"]) == 100.3

    # Already holding -> skip duplicate BUY
    fake_ctx.positions["SNDK.US"] = 49
    res_dup = await om.submit_signal(us_buy)
    assert res_dup["accepted"] is False
    assert res_dup["status"] == "ALREADY_HOLDING"

    # US SELL closes exact available_quantity (49) and writes dual-write PnL to SQLite paper ledger
    us_sell = us_buy.model_copy(
        update={
            "signal_id": "s2",
            "side": SignalSide.SELL,
            "price": 103.0,
            "timestamp": datetime(2026, 12, 2, 20, 55, tzinfo=timezone.utc),
        }
    )
    res_sell = await om.submit_signal(us_sell)
    assert res_sell["accepted"] is True
    assert res_sell["quantity"] == 49
    assert res_sell["local_ledger"]["recorded"] is True
    assert res_sell["local_ledger"]["realized_pnl"] > 0

    pos_row = db.get_paper_position("open_momentum_intraday", "SNDK.US")
    assert pos_row is not None
    assert pos_row["quantity"] == 0
    assert pos_row["wins"] == 1
    assert pos_row["realized_pnl"] > 0
    trades = db.list_paper_trades(limit=10, strategy="open_momentum_intraday")
    assert len(trades) == 2
    assert trades[0]["broker_order_id"] == "PAPER-2"

    # 2. HK ETF BUY (HK$35,000 @ HK$17.18 -> 2000 shares lot-aligned, passes HKD risk cap!)
    hk_buy = Signal(
        signal_id="s3",
        strategy="fast_trend_guard",
        symbol="7709.HK",
        market=Market.HK,
        period=Period.DAY,
        side=SignalSide.BUY,
        price=17.18,
        timestamp=datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc),
        reason="test hk buy",
    )
    res_hk = await om.submit_signal(hk_buy)
    assert res_hk["accepted"] is True
    assert res_hk["quantity"] % 100 == 0
    assert res_hk["quantity"] == 2000

    # 3. CN A-share hard blocked
    cn_buy = hk_buy.model_copy(update={"symbol": "159915.SZ", "market": Market.CN, "price": 2.5})
    res_cn = await om.submit_signal(cn_buy)
    assert res_cn["accepted"] is False
    assert res_cn["status"] == "CN_BLOCKED"

    # 4. Non-paper channel hard rejected in PAPER mode!
    live_ctx = _FakePaperTradeCtx(channel="lb_hk_live")
    om_bad = OrderManager(ExecutionMode.PAPER, RiskManager(), db, trade_ctx=live_ctx)  # type: ignore[arg-type]
    import pytest

    with pytest.raises(RuntimeError, match="非模拟账户通道"):
        await om_bad.submit_signal(us_buy)


def test_open_momentum_mid_session_restart_recovers_open_and_blocks_false_buy() -> None:
    """Reproduce 2026-12-02 09:50 ET restart bug: must NOT fire false BUY and must recover 09:30 day_open."""
    from cairn.core.models import Position
    from cairn.strategy.base import StrategyContext
    from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy

    strat = OpenMomentumIntradayStrategy("st_sndk_open_mom_1m", {"opening_minutes": 15, "min_open_ret_pct": 0.8})
    ctx = StrategyContext(max_history=300, record_indicators=True)

    # Warmed-up bars 09:30..09:49 ET (14:30..14:49 UTC in EST): opened 89.01, at 09:44 closed 88.297 (-0.80%)
    warm_bars = [
        Bar(
            symbol="SNDK.US",
            market=Market.US,
            period=Period.MIN_1,
            timestamp=datetime(2026, 12, 2, 14, 30 + m, tzinfo=timezone.utc),
            open=89.01 if m == 0 else 88.2,
            high=89.5,
            low=87.6,
            close=88.297 if m == 14 else 88.4,
            volume=300_000,
            raw_volume=300_000,
            turnover=26_000_000.0,
        )
        for m in range(20)
    ]
    for hb in warm_bars:
        ctx.push_bar(hb)

    # First live bar after restart at 09:50 ET (14:50 UTC) jumps +1.10% within 1 minute (90.23 -> 91.225)
    bar_0950 = Bar(
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        timestamp=datetime(2026, 12, 2, 14, 50, tzinfo=timezone.utc),
        open=90.23,
        high=91.266,
        low=90.20,
        close=91.225,
        volume=717_304,
        raw_volume=717_304,
        turnover=65_000_000.0,
    )
    ctx.push_bar(bar_0950)
    sigs = strat.on_bar(bar_0950, ctx)
    assert sigs == [], "Mid-session restart past opening window must NEVER fire a false BUY!"
    # True day_open recovered from 09:30 bar (89.01), not 09:50 bar (90.23)
    st = ctx.state["open_mom:st_sndk_open_mom_1m:SNDK.US"]
    assert st["day_open"] == 89.01
    assert st["evaluated"] is True

    # Hydrated paper position survives restart -> triggers hard stop-loss & EOD 15:55 ET flat exit!
    ctx.positions["SNDK.US"] = Position(
        symbol="SNDK.US",
        market=Market.US,
        quantity=54,
        available_quantity=54,
        avg_cost=91.2433,
        last_price=91.225,
    )
    # 15:55 ET = 20:55 UTC (EST) -> mandatory EOD flat exit
    bar_eod = bar_0950.model_copy(
        update={
            "timestamp": datetime(2026, 12, 2, 20, 55, tzinfo=timezone.utc),
            "open": 92.0,
            "close": 92.1,
        }
    )
    ctx.push_bar(bar_eod)
    eod_sigs = strat.on_bar(bar_eod, ctx)
    assert len(eod_sigs) == 1
    assert eod_sigs[0].side == SignalSide.SELL
    assert "尾盘强制平仓" in eod_sigs[0].reason

    # Once QuoteHub syncs ctx.positions back to qty=0 after SELL, 15:56 ET must NOT double-SELL
    ctx.positions["SNDK.US"] = Position(
        symbol="SNDK.US",
        market=Market.US,
        quantity=0,
        available_quantity=0,
        avg_cost=0.0,
        last_price=92.1,
    )
    bar_1556 = bar_eod.model_copy(update={"timestamp": datetime(2026, 12, 2, 20, 56, tzinfo=timezone.utc)})
    ctx.push_bar(bar_1556)
    assert strat.on_bar(bar_1556, ctx) == []


def test_open_momentum_early_session_restart_still_evaluates_at_15m() -> None:
    """Restarting BEFORE the 15m window closes (e.g. 09:38 ET) must still evaluate accurately at 09:44 ET."""
    from cairn.strategy.base import StrategyContext
    from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy

    strat = OpenMomentumIntradayStrategy("st_sndk_open_mom_1m", {"opening_minutes": 15, "min_open_ret_pct": 0.8})
    ctx = StrategyContext(max_history=300)

    # Warmed up 09:30..09:37 ET (8 bars), opened at 100.0
    for m in range(8):
        ctx.push_bar(
            Bar(
                symbol="SNDK.US",
                market=Market.US,
                period=Period.MIN_1,
                timestamp=datetime(2026, 12, 2, 14, 30 + m, tzinfo=timezone.utc),
                open=100.0 if m == 0 else 100.4,
                high=100.6,
                low=99.9,
                close=100.5,
                volume=100_000,
                raw_volume=100_000,
                turnover=10_000_000.0,
            )
        )

    # Live bars resume at 09:38..09:44 ET; at 09:44 ET close=101.5 (+1.5% vs true 09:30 open 100.0)
    fired = []
    for m in range(8, 15):
        b = Bar(
            symbol="SNDK.US",
            market=Market.US,
            period=Period.MIN_1,
            timestamp=datetime(2026, 12, 2, 14, 30 + m, tzinfo=timezone.utc),
            open=101.2,
            high=101.6,
            low=101.1,
            close=101.5,
            volume=120_000,
            raw_volume=120_000,
            turnover=12_000_000.0,
        )
        ctx.push_bar(b)
        fired.extend(strat.on_bar(b, ctx))
    assert len(fired) == 1
    assert fired[0].side == SignalSide.BUY
    assert fired[0].indicators["day_open"] == 100.0
    assert fired[0].indicators["open_window_ret_pct"] == 1.5


def test_web_paper_summary_endpoint(tmp_path) -> None:
    """GET /api/paper/summary returns strategy scorecard, MTM PnL, positions, trades, and safe broker guardrail."""
    from fastapi.testclient import TestClient

    from cairn.core.config import CairnSettings
    from cairn.data.quota import StateDatabase
    from cairn.data.storage import MarketDataStore
    from cairn.web.app import create_app

    data_dir = tmp_path / "data"
    settings = CairnSettings(cairn_data_dir=data_dir)
    app = create_app(settings=settings)
    db = StateDatabase(data_dir / "cairn_state.sqlite")
    store = MarketDataStore(data_dir, db)

    # Seed one 1m bar so MTM picks up 92.50 vs avg_cost 91.2433
    store.save_bars(
        [
            Bar(
                symbol="SNDK.US",
                market=Market.US,
                period=Period.MIN_1,
                timestamp=datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc),
                open=92.0,
                high=92.6,
                low=91.9,
                close=92.5,
                volume=100_000,
                raw_volume=100_000,
                turnover=9_250_000.0,
            )
        ]
    )
    db.record_paper_ledger_trade(
        trade_id="t1",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market="US",
        currency="USD",
        side="BUY",
        quantity=54,
        fill_price=91.225,
        fees=0.99,
        broker_order_id="1312793096320192512",
        broker_status="SUBMITTED",
        reason="test buy",
        executed_at="2026-12-02T14:50:00+00:00",
    )

    client = TestClient(app)
    resp = client.get("/api/paper/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["totals"]["open_positions_count"] == 1
    assert body["totals"]["trades_count"] == 1
    assert body["broker"]["status"] == "skipped"
    assert len(body["positions"]) == 1
    pos = body["positions"][0]
    assert pos["symbol"] == "SNDK.US"
    assert pos["last_price"] == 92.5
    assert pos["unrealized_pnl"] > 0

    # With include_broker=true outside PAPER+token mode -> safe not_paper_mode (never touches live account)
    resp2 = client.get("/api/paper/summary?include_broker=true")
    assert resp2.status_code == 200
    assert resp2.json()["broker"]["status"] == "not_paper_mode"


def _make_parabolic_crash_bars(
    symbol: str = "AGQ.US",
    *,
    crash_open: float = 135.0,
    crash_low: float = 80.0,
    crash_close: float = 85.0,
) -> list[Bar]:
    """Build synthetic daily bars: flat base -> steady uptrend -> parabolic climax -> flash crash."""
    base = datetime(2025, 1, 2, 21, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    # 25 flat warmup bars at 50.0
    for i in range(25):
        bars.append(
            Bar(
                symbol=symbol,
                market=Market.US,
                period=Period.DAY,
                timestamp=base + timedelta(days=i),
                open=50.0,
                high=50.5,
                low=49.5,
                close=50.0,
                volume=100_000,
                raw_volume=100_000,
                turnover=5_000_000.0,
            )
        )
    # 20 steady uptrend bars (50 -> 90)
    px = 50.0
    for i in range(25, 45):
        op = px
        cl = px * 1.03
        bars.append(
            Bar(
                symbol=symbol,
                market=Market.US,
                period=Period.DAY,
                timestamp=base + timedelta(days=i),
                open=op,
                high=cl * 1.01,
                low=op * 0.99,
                close=cl,
                volume=150_000,
                raw_volume=150_000,
                turnover=cl * 150_000,
            )
        )
        px = cl
    # 10 parabolic surge bars (+8%/day -> dist_slow easily exceeds 35%)
    for i in range(45, 55):
        op = px
        cl = px * 1.08
        bars.append(
            Bar(
                symbol=symbol,
                market=Market.US,
                period=Period.DAY,
                timestamp=base + timedelta(days=i),
                open=op,
                high=cl * 1.02,
                low=op * 0.99,
                close=cl,
                volume=300_000,
                raw_volume=300_000,
                turnover=cl * 300_000,
            )
        )
        px = cl
    # Flash crash bar (gap-down or intraday touch)
    bars.append(
        Bar(
            symbol=symbol,
            market=Market.US,
            period=Period.DAY,
            timestamp=base + timedelta(days=55),
            open=crash_open,
            high=max(crash_open, crash_close) * 1.02,
            low=crash_low,
            close=crash_close,
            volume=800_000,
            raw_volume=800_000,
            turnover=crash_close * 800_000,
        )
    )
    # Follow-up bar after crash
    bars.append(
        Bar(
            symbol=symbol,
            market=Market.US,
            period=Period.DAY,
            timestamp=base + timedelta(days=56),
            open=crash_close * 0.95,
            high=crash_close,
            low=crash_close * 0.90,
            close=crash_close * 0.92,
            volume=500_000,
            raw_volume=500_000,
            turnover=crash_close * 460_000,
        )
    )
    return bars


def test_fast_trend_guard_v2_climax_stop_gap_down_and_intraday_touch() -> None:
    # 1. Gap-down flash crash below resting stop -> fills honestly at crash_open (minus slippage), not at stop_price
    bars_gap = _make_parabolic_crash_bars(crash_open=135.0, crash_low=80.0, crash_close=85.0)
    strat = create_strategy(
        "fast_trend_guard",
        params={"fast_period": 5, "slow_period": 20, "climax_trail_pct": 18.0, "hard_stop_pct": 0.0},
    )
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=0.0)
    res_gap = engine.run("AGQ.US", Period.DAY, bars_gap, strat, record_indicators=True)

    assert "stop_price" in res_gap.indicator_series
    assert res_gap.indicator_panes.get("stop_price") == "main"
    sell_fills = [f for f in res_gap.fills if f.side == SignalSide.SELL]
    assert len(sell_fills) == 1
    assert "高潮盘中移动止损触发" in sell_fills[0].reason
    assert sell_fills[0].timestamp == bars_gap[55].timestamp
    assert sell_fills[0].price == pytest.approx(135.0, rel=1e-4)

    # 2. Intraday touch (opens above stop, dips below stop, closes back above stop) -> fills at stop_price + 1-bar cooldown
    peak_before_crash = max(b.high for b in bars_gap[25:55])
    expected_stop = peak_before_crash * (1.0 - 0.18)
    bars_touch = _make_parabolic_crash_bars(
        crash_open=expected_stop * 1.05,
        crash_low=expected_stop * 0.94,
        crash_close=expected_stop * 1.04,
    )
    strat2 = create_strategy(
        "fast_trend_guard",
        params={"fast_period": 5, "slow_period": 20, "climax_trail_pct": 18.0, "hard_stop_pct": 0.0},
    )
    res_touch = engine.run("AGQ.US", Period.DAY, bars_touch, strat2, record_indicators=True)
    sells_touch = [f for f in res_touch.fills if f.side == SignalSide.SELL]
    assert len(sells_touch) == 1
    assert sells_touch[0].timestamp == bars_touch[55].timestamp
    assert sells_touch[0].price == pytest.approx(expected_stop, rel=1e-3)
    # 1-bar cooldown: must NOT immediately re-buy on day 56 open after stopping out on day 55
    buys_after_stop = [f for f in res_touch.fills if f.side == SignalSide.BUY and f.timestamp > sells_touch[0].timestamp]
    assert len(buys_after_stop) == 0


def test_fast_trend_guard_v2_hard_stop_and_legacy_mode() -> None:
    bars = _make_daily_bars("SNDK.US", count=95)
    engine = BacktestEngine(initial_capital=100_000.0, slippage_bps=2.0)

    # Hard stop mode arms stop_price while holding even without climax
    strat_hard = create_strategy(
        "fast_trend_guard",
        params={"fast_period": 5, "slow_period": 20, "climax_trail_pct": 0.0, "hard_stop_pct": 12.0},
    )
    res_hard = engine.run("SNDK.US", Period.DAY, bars, strat_hard, record_indicators=True)
    assert res_hard.total_trades >= 1
    assert "stop_price" in res_hard.indicator_series
    assert res_hard.indicator_panes.get("stop_price") == "main"

    # Legacy mode (crash_atr_mult=0, climax_trail_pct=0, hard_stop_pct=0) has no stop_price series
    strat_legacy = create_strategy(
        "fast_trend_guard",
        params={
            "fast_period": 5,
            "slow_period": 15,
            "max_chase_pct": 25.0,
            "crash_atr_mult": 0.0,
            "profit_cushion_pct": 0.0,
            "climax_trail_pct": 0.0,
            "hard_stop_pct": 0.0,
        },
    )
    res_legacy = engine.run("SNDK.US", Period.DAY, bars, strat_legacy, record_indicators=True)
    assert res_legacy.total_trades >= 1
    assert "stop_price" not in res_legacy.indicator_series
