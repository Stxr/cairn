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

    # Drawdown > 25% triggers drawdown brake
    plan_brake = build_alpha_plan(store, cfg, current_drawdown_pct=0.28)
    assert plan_brake.leverage_scale == cfg.drawdown_brake_scale
    assert plan_brake.diagnostics["total_gross_leverage"] < plan_normal.diagnostics["total_gross_leverage"]

    # Drawdown >= 45% triggers hard kill (0 target leverage)
    plan_kill = build_alpha_plan(store, cfg, current_drawdown_pct=0.46)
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


def test_rebalancer_skips_inflight_and_waits_for_close_settlement(tmp_path: Path) -> None:
    db, store = _seed_synthetic_store(tmp_path)
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_AUTH_MODE="token",
        CAIRN_EXECUTION_MODE=ExecutionMode.PAPER,
    )
    cfg = AlphaCampaignConfig(us_top_k=2, us_short_k=0, hk_core_top_k=0)

    # Plan will pick top 2 US symbols (US11.US and US10.US).
    # Pretend we hold US00.US (must close) and US10.US already has an in-flight WaitToNew order.
    call_log: list[str] = []

    fake_tctx = MagicMock()
    fake_tctx.account_balance = AsyncMock(
        return_value=[
            SimpleNamespace(
                currency="HKD",
                net_assets=Decimal("780000"),
                buy_power=Decimal("300000"),
                max_finance_amount=Decimal("2000000"),
                cash_infos=[],
            )
        ]
    )
    fake_tctx.stock_positions = AsyncMock(
        return_value=SimpleNamespace(
            channels=[
                SimpleNamespace(
                    account_channel="lb_papertrading",
                    positions=[
                        SimpleNamespace(
                            symbol="US00.US",
                            quantity=Decimal("100"),
                            available_quantity=Decimal("100"),
                            cost_price=Decimal("50.0"),
                            currency="USD",
                        )
                    ],
                )
            ]
        )
    )
    fake_tctx.today_orders = AsyncMock(
        return_value=[
            SimpleNamespace(symbol="US10.US", status="OrderStatus.WaitToNew"),
        ]
    )

    async def fake_est(**kwargs):
        call_log.append(f"est:{kwargs['symbol']}")
        return SimpleNamespace(cash_max_qty=Decimal("1000"), margin_max_qty=Decimal("1000"))

    async def fake_submit(**kwargs):
        call_log.append(f"submit:{kwargs['symbol']}")
        return SimpleNamespace(order_id=f"oid-{kwargs['symbol']}")

    async def fake_detail(order_id: str):
        call_log.append(f"detail:{order_id}")
        return SimpleNamespace(status="OrderStatus.Filled")

    fake_tctx.estimate_max_purchase_quantity = AsyncMock(side_effect=fake_est)
    fake_tctx.submit_order = AsyncMock(side_effect=fake_submit)
    fake_tctx.order_detail = AsyncMock(side_effect=fake_detail)

    fake_qctx = MagicMock()
    fake_qctx.quote = AsyncMock(
        side_effect=lambda syms: [
            SimpleNamespace(symbol=s, last_done=Decimal("100.0"), prev_close=Decimal("100.0"))
            for s in syms
        ]
    )

    rebal = PaperPortfolioRebalancer(
        settings=settings,
        state_db=db,
        store=store,
        trade_ctx=fake_tctx,
        quote_ctx=fake_qctx,
        config=cfg,
    )
    res = asyncio.run(
        rebal.execute_rebalance(
            markets={"US"},
            execute=True,
            close_settle_timeout_sec=1.0,
        )
    )
    by_sym = {r["symbol"]: r for r in res["execution_results"]}
    assert by_sym["US10.US"]["status"] == "SKIPPED_INFLIGHT"
    assert by_sym["US00.US"]["accepted"] is True
    assert by_sym["US11.US"]["accepted"] is True
    # Closing order US00.US MUST be polled via order_detail BEFORE opening order US11.US runs estimate/submit
    assert call_log.index("submit:US00.US") < call_log.index("detail:oid-US00.US")
    assert call_log.index("detail:oid-US00.US") < call_log.index("est:US11.US")


def test_hk_semi2x_blocks_on_live_soxx_crash_and_stale_data(tmp_path: Path) -> None:
    _, store = _seed_synthetic_store(tmp_path)
    cfg = AlphaCampaignConfig(us_top_k=4, us_short_k=2, hk_core_top_k=3)

    # Normal synthetic SOXX is bullish & fresh -> 7709.HK enters
    plan_bull = build_alpha_plan(store, cfg)
    assert "7709.HK" in {l.symbol for l in plan_bull.legs}

    # Live overnight SOXX crash (-5%) MUST trigger hard circuit breaker and block 7709.HK
    plan_crash = build_alpha_plan(
        store,
        cfg,
        live_soxx_quote={"last_done": 128.74, "prev_close": 135.55, "trade_date": "20261210"},
    )
    assert "7709.HK" not in {l.symbol for l in plan_crash.legs}
    assert plan_crash.diagnostics["hk_semi2x"]["7709.HK"]["us_semi_crash"] is True
    assert plan_crash.diagnostics["hk_semi2x"]["7709.HK"]["used_live_soxx"] is True


def test_rebalancer_scales_weights_within_broker_im_budget(tmp_path: Path) -> None:
    db, store = _seed_synthetic_store(tmp_path)
    settings = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_AUTH_MODE="token",
        CAIRN_EXECUTION_MODE=ExecutionMode.PAPER,
    )
    cfg = AlphaCampaignConfig(us_long_gross=2.20, us_short_gross=1.00, us_top_k=4, us_short_k=2, hk_core_gross=0.0, hk_core_top_k=0)

    fake_tctx = MagicMock()
    fake_tctx.account_balance = AsyncMock(
        return_value=[
            SimpleNamespace(
                currency="HKD",
                net_assets=Decimal("700000"),
                buy_power=Decimal("700000"),
                max_finance_amount=Decimal("3200000"),
                cash_infos=[],
            )
        ]
    )
    fake_tctx.stock_positions = AsyncMock(
        return_value=SimpleNamespace(channels=[SimpleNamespace(account_channel="lb_papertrading", positions=[])])
    )
    # Pretend every symbol has IM = 1.00 -> total raw IM = 3.20 > 0.92 -> must proportionally scale down to <= 0.92!
    fake_tctx.margin_ratio = AsyncMock(return_value=SimpleNamespace(im_factor=Decimal("1.00"), mm_factor=Decimal("1.00")))

    fake_qctx = MagicMock()
    fake_qctx.quote = AsyncMock(
        side_effect=lambda syms: [
            SimpleNamespace(symbol=s, last_done=Decimal("100.0"), prev_close=Decimal("100.0"))
            for s in syms
        ]
    )

    rebal = PaperPortfolioRebalancer(
        settings=settings, state_db=db, store=store, trade_ctx=fake_tctx, quote_ctx=fake_qctx, config=cfg
    )
    res = asyncio.run(rebal.execute_rebalance(markets={"US"}, execute=False))
    total_abs_w = sum(abs(o["target_weight"]) for o in res["orders_plan"])
    assert 0.85 <= total_abs_w <= 0.93





