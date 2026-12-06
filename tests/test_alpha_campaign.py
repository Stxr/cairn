"""Offline unit tests for Cairn Alpha Campaign factor scoring, paper rebalancer guardrails, and QuoteHub position sync."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import polars as pl
import pytest

from cairn.core.config import CairnSettings
from cairn.core.models import Bar, ExecutionMode, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OrderManager
from cairn.execution.paper_rebalancer import (
    PaperPortfolioRebalancer,
    compute_current_drawdown_pct,
    compute_rebalance_deltas,
)
from cairn.execution.risk import RiskManager
from cairn.live.quote_hub import QuoteHub
from cairn.notify.dispatcher import SignalDispatcher
from cairn.research.alpha_campaign import AlphaCampaignConfig, build_alpha_features, build_alpha_plan
from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy


def _seed_synthetic_store(tmp_path: Path) -> tuple[StateDatabase, MarketDataStore]:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    base_dt = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    # Seed 15 US symbols + 10 HK symbols + SOXX.US + 7709.HK + 7747.HK with 160 trading days
    specs: list[tuple[str, float, float]] = []
    for i in range(12):
        specs.append((f"US{i:02d}.US", 50.0 + i * 5.0, 0.002 * (i - 5)))
    specs.append(("SOXX.US", 100.0, 0.006))
    for i in range(8):
        specs.append((f"{1000 + i}.HK", 20.0 + i * 3.0, 0.0015 * (i - 3)))
    specs.append(("7709.HK", 10.0, 0.008))
    specs.append(("7747.HK", 20.0, -0.003))

    for sym, start_px, drift in specs:
        bars: list[Bar] = []
        px = start_px
        mkt = Market.from_symbol(sym)
        for d in range(210):
            ts = base_dt + timedelta(days=d)
            if ts.weekday() >= 5:
                continue
            o = px * (1.0 + drift * 0.4)
            c = o * (1.0 + drift * 0.6 + (0.004 if d % 2 == 0 else -0.002))
            h = max(o, c) * 1.01
            lo = min(o, c) * 0.99
            bars.append(
                Bar(
                    symbol=sym,
                    market=mkt,
                    period=Period.DAY,
                    timestamp=ts,
                    open=round(o, 4),
                    high=round(h, 4),
                    low=round(lo, 4),
                    close=round(c, 4),
                    volume=1_000_000,
                    raw_volume=1_000_000,
                    turnover=c * 1_000_000,
                )
            )
            px = c
        store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
        db.upsert_sync_coverage(
            symbol=sym,
            period=Period.DAY.value,
            session=TradeSessionFilter.INTRADAY.value,
            earliest_ts=bars[0].timestamp,
            latest_ts=bars[-1].timestamp,
            bar_count=len(bars),
        )
    return db, store


def test_build_alpha_plan_and_drawdown_brake(tmp_path: Path) -> None:
    _, store = _seed_synthetic_store(tmp_path)
    cfg = AlphaCampaignConfig(us_top_k=4, us_short_k=2, hk_core_top_k=3)

    plan_normal = build_alpha_plan(store, cfg, current_drawdown_pct=0.02)
    assert plan_normal.leverage_scale == 1.0
    assert len(plan_normal.legs) > 0
    # 7709.HK has positive drift + SOXX bullish -> included; 7747.HK has negative drift -> excluded
    syms = {l.symbol for l in plan_normal.legs}
    assert "7709.HK" in syms
    assert "7747.HK" not in syms
    assert plan_normal.diagnostics["total_gross_leverage"] <= cfg.max_total_gross_leverage + 1e-4

    # Drawdown > 15% triggers drawdown brake
    plan_brake = build_alpha_plan(store, cfg, current_drawdown_pct=0.18)
    assert plan_brake.leverage_scale == cfg.drawdown_brake_scale
    assert plan_brake.diagnostics["total_gross_leverage"] < plan_normal.diagnostics["total_gross_leverage"]

    # Drawdown >= 30% triggers hard kill (0 target leverage)
    plan_kill = build_alpha_plan(store, cfg, current_drawdown_pct=0.31)
    assert plan_kill.leverage_scale == 0.0
    assert plan_kill.legs == []


def test_compute_rebalance_deltas_ordering_and_preserve() -> None:
    deltas = compute_rebalance_deltas(
        nav_hkd=780_000.0,
        usd_to_hkd=7.80,
        target_weights={
            "NVDA.US": 0.25,
            "NFLX.US": -0.15,
            "7709.HK": 0.20,
            "600519.SH": 0.20,  # MUST be ignored (CN hard block)
        },
        current_positions={
            "AGQ.US": 70,     # preserved manual holding
            "SNDK.US": 54,    # should be closed FIRST
        },
        prices={"NVDA.US": 100.0, "NFLX.US": 100.0, "7709.HK": 15.0, "AGQ.US": 34.0, "SNDK.US": 88.0, "600519.SH": 1500.0},
        lot_sizes={"7709.HK": 100},
        preserve_symbols={"AGQ.US"},
        markets={"US", "HK"},
    )
    syms = [d["symbol"] for d in deltas]
    assert "AGQ.US" not in syms
    assert "600519.SH" not in syms
    # Closing SNDK.US MUST come before opening new positions
    assert deltas[0]["symbol"] == "SNDK.US"
    assert deltas[0]["side"] == "SELL"
    assert deltas[0]["target_qty"] == 0
    # 7709.HK must be lot-rounded to multiples of 100
    hk_item = next(d for d in deltas if d["symbol"] == "7709.HK")
    assert hk_item["target_qty"] % 100 == 0
    assert hk_item["target_qty"] > 0
    # NFLX.US should open a short
    nf_item = next(d for d in deltas if d["symbol"] == "NFLX.US")
    assert nf_item["side"] == "SELL"
    assert nf_item["is_opening_short"] is True


def test_paper_rebalancer_blocks_oauth_and_live_channel(tmp_path: Path) -> None:
    db, store = _seed_synthetic_store(tmp_path)
    # 1) OAuth mode must be hard-blocked
    settings_oauth = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_AUTH_MODE="oauth",
        CAIRN_EXECUTION_MODE=ExecutionMode.PAPER,
    )
    rebal = PaperPortfolioRebalancer(
        settings=settings_oauth,
        state_db=db,
        store=store,
        trade_ctx=MagicMock(),
        quote_ctx=MagicMock(),
    )
    with pytest.raises(RuntimeError, match="OAuth"):
        asyncio.run(rebal.fetch_account_snapshot())

    # 2) Non-paper broker channel must be hard-blocked even in token mode
    settings_tok = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_AUTH_MODE="token",
        CAIRN_EXECUTION_MODE=ExecutionMode.PAPER,
    )
    fake_tctx = MagicMock()
    fake_tctx.account_balance = AsyncMock(return_value=[])
    fake_tctx.stock_positions = AsyncMock(
        return_value=SimpleNamespace(channels=[SimpleNamespace(account_channel="lb_live_prod", positions=[])])
    )
    rebal2 = PaperPortfolioRebalancer(
        settings=settings_tok,
        state_db=db,
        store=store,
        trade_ctx=fake_tctx,
        quote_ctx=MagicMock(),
    )
    with pytest.raises(RuntimeError, match="非模拟账户通道"):
        asyncio.run(rebal2.fetch_account_snapshot())


def test_quotehub_syncs_broker_positions_on_startup(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    fake_tctx = MagicMock()
    fake_tctx.stock_positions = AsyncMock(
        return_value=SimpleNamespace(
            channels=[
                SimpleNamespace(
                    account_channel="lb_papertrading",
                    positions=[
                        SimpleNamespace(
                            symbol="SNDK.US",
                            quantity=Decimal("54"),
                            available_quantity=Decimal("54"),
                            cost_price=Decimal("91.18"),
                        )
                    ],
                )
            ]
        )
    )
    oms = OrderManager(
        mode=ExecutionMode.PAPER,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=fake_tctx,
    )
    strat = OpenMomentumIntradayStrategy(name="st_sndk_open_mom_1m")
    hub = QuoteHub(
        sdk_config=MagicMock(),
        store=store,
        dispatcher=SignalDispatcher(notifiers=[], state_db=db),
        strategies=[(strat, Period.MIN_1, ["SNDK.US"])],
        symbol_sessions={"SNDK.US": TradeSessionFilter.INTRADAY},
        order_manager=oms,
    )
    asyncio.run(hub._sync_broker_positions_into_ctx([("SNDK.US", Period.MIN_1, TradeSessionFilter.INTRADAY)]))
    assert hub.ctx.position_qty("SNDK.US") == 54
    assert hub.ctx.positions["SNDK.US"].avg_cost == pytest.approx(91.18)


def test_drawdown_calculation() -> None:
    st = {"baseline_nav_hkd": 740_000.0, "peak_nav_hkd": 900_000.0}
    assert compute_current_drawdown_pct(st, 810_000.0) == pytest.approx(0.10)
    assert compute_current_drawdown_pct(st, 950_000.0) == pytest.approx(0.0)


def test_oms_shadow_only_never_calls_broker(tmp_path: Path) -> None:
    from cairn.core.models import Signal, SignalSide

    db = StateDatabase(tmp_path / "state.sqlite")
    fake_tctx = MagicMock()
    fake_tctx.submit_order = AsyncMock()
    oms = OrderManager(
        mode=ExecutionMode.PAPER,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=fake_tctx,
        shadow_only=True,
    )
    buy_sig = Signal(
        signal_id="sig-buy-1",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=100.0,
        timestamp=datetime(2026, 12, 3, 14, 45, tzinfo=timezone.utc),
        reason="shadow buy test",
    )
    res_buy = asyncio.run(oms.submit_signal(buy_sig))
    assert res_buy["accepted"] is False
    assert res_buy["status"] == "SHADOW_ONLY"
    fake_tctx.submit_order.assert_not_called()
    pos = db.get_paper_position("st_sndk_open_mom_1m", "SNDK.US")
    assert pos is not None and int(pos["quantity"]) == 49  # 5000 // 100.30 = 49

    sell_sig = Signal(
        signal_id="sig-sell-1",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        side=SignalSide.SELL,
        price=105.0,
        timestamp=datetime(2026, 12, 3, 20, 55, tzinfo=timezone.utc),
        reason="shadow sell test",
    )
    res_sell = asyncio.run(oms.submit_signal(sell_sig))
    assert res_sell["accepted"] is False
    assert res_sell["status"] == "SHADOW_ONLY"
    fake_tctx.submit_order.assert_not_called()
    pos_after = db.get_paper_position("st_sndk_open_mom_1m", "SNDK.US")
    assert pos_after is not None and int(pos_after["quantity"]) == 0
    assert float(pos_after["realized_pnl"]) > 0


def test_catalyst_overlay_veto_cap_and_expiry(tmp_path: Path) -> None:
    from cairn.research.alpha_campaign import CatalystOverlayItem, upsert_catalyst

    _, store = _seed_synthetic_store(tmp_path)
    cat_path = tmp_path / "catalysts.json"
    # Active LONG catalyst on non-cached symbol NET.US
    upsert_catalyst(
        cat_path,
        CatalystOverlayItem(
            symbol="NET.US",
            direction="LONG",
            weight=0.12,
            theme="NSA_PQC",
            thesis="NSA post-quantum migration mandate",
            expires_at="2027-01-15",
        ),
    )
    # Expired catalyst must be ignored
    upsert_catalyst(
        cat_path,
        CatalystOverlayItem(
            symbol="OLD.US",
            direction="LONG",
            weight=0.15,
            theme="Expired",
            thesis="stale",
            expires_at="2020-01-01",
        ),
    )
    # VETO_LONG blocks US11.US (which has the strongest synthetic upward drift)
    upsert_catalyst(
        cat_path,
        CatalystOverlayItem(
            symbol="US11.US",
            direction="VETO_LONG",
            weight=0.0,
            theme="NegativeNews",
            thesis="regulatory probe",
            expires_at="2027-01-15",
        ),
    )

    plan = build_alpha_plan(
        store,
        AlphaCampaignConfig(us_top_k=4, us_short_k=2, hk_core_top_k=3),
        as_of_date="2026-12-03",
        catalysts_path=cat_path,
    )
    syms = {l.symbol for l in plan.legs}
    assert "NET.US" in syms
    assert "OLD.US" not in syms
    assert "US11.US" not in syms
    assert any("VETO_LONG:US11.US" in v for v in plan.diagnostics.get("catalyst_vetoes", []))


