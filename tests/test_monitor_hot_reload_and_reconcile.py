"""Offline unit tests for live monitor strategy hot-sync, DB policy gating, and paper position reconciliation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import (
    Bar,
    ExecutionMode,
    Market,
    Period,
    Signal,
    SignalSide,
    TradeSessionFilter,
)
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OrderManager
from cairn.execution.risk import RiskManager
from cairn.live.quote_hub import QuoteHub
from cairn.notify.channel import NotificationChannel, NotificationMessage
from cairn.notify.dispatcher import SignalDispatcher
from cairn.service.auth_service import AuthService
from cairn.service.runtime_manager import RuntimeManager
from cairn.strategy.base import BaseStrategy, StrategyContext
from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy
from cairn.web.app import create_app


class _RecordingChannel(NotificationChannel):
    def __init__(self, key: str) -> None:
        self.name = key
        self.channel_key = key
        self.messages: list[NotificationMessage] = []

    def render(self, message: NotificationMessage) -> NotificationMessage:
        return message

    async def deliver(self, rendered: Any) -> bool:
        self.messages.append(rendered)
        return True


class _AlwaysSignalStrategy(BaseStrategy):
    def __init__(self, name: str, side: SignalSide = SignalSide.SELL) -> None:
        super().__init__(name=name, params={})
        self._side = side

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        return [self.make_signal(bar, self._side, reason=f"synthetic {self._side.value}")]


def _make_bar(
    symbol: str = "SNDK.US",
    close: float = 90.0,
    minute: int = 45,
    hour: int = 14,
) -> Bar:
    return Bar(
        symbol=symbol,
        market=Market.from_symbol(symbol),
        period=Period.MIN_1,
        timestamp=datetime(2026, 12, 9, hour, minute, tzinfo=timezone.utc),
        open=close,
        high=close + 0.5,
        low=close - 0.5,
        close=close,
        volume=100_000,
        raw_volume=100_000,
        turnover=close * 100_000,
    )


async def test_quote_hub_db_policy_blocks_disabled_deleted_and_respects_channels_buy_only(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    feishu_ch = _RecordingChannel("feishu")
    weixin_ch = _RecordingChannel("weixin")
    dispatcher = SignalDispatcher(notifiers=[feishu_ch, weixin_ch], state_db=db, cooldown_seconds=0)

    db.upsert_monitor_strategy(
        name="st_test_sell",
        strategy_type="open_momentum_intraday",
        enabled=True,
        period="1m",
        symbols=["SNDK.US"],
        params={},
        channels=["feishu"],
        buy_only=False,
    )
    strat = _AlwaysSignalStrategy("st_test_sell", side=SignalSide.SELL)
    hub = QuoteHub(
        sdk_config=MagicMock(),
        store=store,
        dispatcher=dispatcher,
        strategies=[(strat, Period.MIN_1, ["SNDK.US"])],
        symbol_sessions={"SNDK.US": TradeSessionFilter.INTRADAY},
        managed_by_db=True,
    )

    # 1. Enabled with channels=["feishu"]: only Feishu receives the SELL signal
    await hub._process_confirmed_bar(_make_bar(minute=45), Period.MIN_1)
    assert len(feishu_ch.messages) == 1
    assert len(weixin_ch.messages) == 0

    # 2. Switch to buy_only=True: SELL signal is suppressed from notification
    db.upsert_monitor_strategy(
        name="st_test_sell",
        strategy_type="open_momentum_intraday",
        enabled=True,
        period="1m",
        symbols=["SNDK.US"],
        params={},
        channels=["feishu"],
        buy_only=True,
    )
    await hub._process_confirmed_bar(_make_bar(minute=46), Period.MIN_1)
    assert len(feishu_ch.messages) == 1

    # 3. Disable in SQLite: strategy is immediately skipped on next bar
    db.upsert_monitor_strategy(
        name="st_test_sell",
        strategy_type="open_momentum_intraday",
        enabled=False,
        period="1m",
        symbols=["SNDK.US"],
        params={},
        channels=[],
        buy_only=False,
    )
    await hub._process_confirmed_bar(_make_bar(minute=47), Period.MIN_1)
    assert len(feishu_ch.messages) == 1
    assert len(weixin_ch.messages) == 0

    # 4. Delete from SQLite: still skipped
    db.delete_monitor_strategy("st_test_sell")
    await hub._process_confirmed_bar(_make_bar(minute=48), Period.MIN_1)
    assert len(feishu_ch.messages) == 1

    # 5. Once hub.stop() is called, even standalone bars are ignored immediately
    hub._managed_by_db = False
    hub.stop()
    processed = await hub._process_confirmed_bar(_make_bar(minute=49), Period.MIN_1)
    assert processed is False
    assert len(feishu_ch.messages) == 1


async def test_oms_reconciles_phantom_paper_position_on_broker_zero_but_preserves_locked(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)

    # Seed open shadow position (51 shares @ 97.015) as if bought on Dec 3
    db.record_paper_ledger_trade(
        trade_id="buy-dec3",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market="US",
        currency="USD",
        side="BUY",
        quantity=51,
        fill_price=97.015,
        fees=0.99,
        broker_order_id="PAPER-BUY-1",
        broker_status="SUBMITTED",
        executed_at="2026-12-03T14:44:00+00:00",
    )

    class _FakePaperTradeCtx:
        def __init__(self, total_qty: int, avail_qty: int) -> None:
            self.total_qty = total_qty
            self.avail_qty = avail_qty
            self.submitted: list[dict[str, Any]] = []

        async def stock_positions(self, symbols: list[str] | None = None):
            positions = []
            if self.total_qty > 0 or self.avail_qty > 0:
                positions.append(
                    SimpleNamespace(
                        symbol="SNDK.US",
                        quantity=self.total_qty,
                        available_quantity=self.avail_qty,
                        cost_price=97.0,
                    )
                )
            return SimpleNamespace(
                channels=[SimpleNamespace(account_channel="lb_papertrading", positions=positions)]
            )

        async def submit_order(self, **kwargs):
            self.submitted.append(kwargs)
            return SimpleNamespace(order_id="SHOULD-NOT-RUN")

    sell_sig = Signal(
        signal_id="sell-stop-1",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        side=SignalSide.SELL,
        price=90.5,
        timestamp=datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc),
        reason="盘中硬止损离场：较入场参考价回撤 -6.73%",
    )

    # Case 1: avail == 0, total == 51 (locked / pending order) -> MUST NOT zero out shadow position
    locked_ctx = _FakePaperTradeCtx(total_qty=51, avail_qty=0)
    oms_locked = OrderManager(
        mode=ExecutionMode.PAPER,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=locked_ctx,  # type: ignore[arg-type]
        shadow_only=False,
    )
    res_locked = await oms_locked.submit_signal(sell_sig)
    assert res_locked["status"] == "NO_AVAILABLE_QTY"
    assert res_locked["broker_total_qty"] == 51
    pos_still_open = db.get_paper_position("st_sndk_open_mom_1m", "SNDK.US")
    assert pos_still_open is not None and int(pos_still_open["quantity"]) == 51

    # Case 2: avail == 0, total == 0 (already closed externally by alpha_campaign) -> reconcile to 0!
    zero_ctx = _FakePaperTradeCtx(total_qty=0, avail_qty=0)
    oms_zero = OrderManager(
        mode=ExecutionMode.PAPER,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=zero_ctx,  # type: ignore[arg-type]
        shadow_only=False,
    )
    ch = _RecordingChannel("feishu")
    hub = QuoteHub(
        sdk_config=MagicMock(),
        store=store,
        dispatcher=SignalDispatcher(notifiers=[ch], state_db=db, cooldown_seconds=0),
        strategies=[(OpenMomentumIntradayStrategy("st_sndk_open_mom_1m"), Period.MIN_1, ["SNDK.US"])],
        symbol_sessions={"SNDK.US": TradeSessionFilter.INTRADAY},
        order_manager=oms_zero,
    )

    # Bar 1: triggers stop-loss once, OMS sees broker total=0 and reconciles shadow ledger to qty=0
    await hub._process_confirmed_bar(_make_bar(close=90.5, hour=15, minute=0), Period.MIN_1)
    pos_after = db.get_paper_position("st_sndk_open_mom_1m", "SNDK.US")
    assert pos_after is not None and int(pos_after["quantity"]) == 0
    assert len(ch.messages) == 1
    assert len(zero_ctx.submitted) == 0

    # Bar 2: strategy now sees qty=0 -> ZERO further SELL signals (breaks the infinite spam loop!)
    await hub._process_confirmed_bar(_make_bar(close=89.0, hour=15, minute=1), Period.MIN_1)
    assert len(ch.messages) == 1


async def test_quote_hub_startup_reconciles_stale_paper_position_when_broker_is_zero(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    db.record_paper_ledger_trade(
        trade_id="buy-stale",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market="US",
        currency="USD",
        side="BUY",
        quantity=51,
        fill_price=97.015,
        fees=0.99,
        broker_order_id="PAPER-1",
        broker_status="SUBMITTED",
        executed_at="2026-12-03T14:44:00+00:00",
    )

    fake_tctx = MagicMock()
    fake_tctx.stock_positions = AsyncMock(
        return_value=SimpleNamespace(channels=[SimpleNamespace(account_channel="lb_papertrading", positions=[])])
    )
    oms = OrderManager(
        mode=ExecutionMode.PAPER,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=fake_tctx,
        shadow_only=False,
    )
    hub = QuoteHub(
        sdk_config=MagicMock(),
        store=store,
        dispatcher=SignalDispatcher(notifiers=[], state_db=db),
        strategies=[(OpenMomentumIntradayStrategy("st_sndk_open_mom_1m"), Period.MIN_1, ["SNDK.US"])],
        symbol_sessions={"SNDK.US": TradeSessionFilter.INTRADAY},
        order_manager=oms,
    )

    await hub._sync_broker_positions_into_ctx([("SNDK.US", Period.MIN_1, TradeSessionFilter.INTRADAY)])
    pos = db.get_paper_position("st_sndk_open_mom_1m", "SNDK.US")
    assert pos is not None and int(pos["quantity"]) == 0
    assert hub._log_hydrated_paper_positions() == 0
    assert hub.ctx.position_qty("SNDK.US") == 0


def test_web_strategy_toggle_and_delete_hot_sync_running_monitor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabling/editing/deleting intraday strategies via Web API must hot-reload or auto-stop QuoteHub."""
    env_path = tmp_path / ".env"
    env_path.write_text(
        "CAIRN_AUTH_MODE=legacy\n"
        "LONGPORT_APP_KEY=test-key\n"
        "LONGPORT_APP_SECRET=test-secret\n"
        "LONGPORT_ACCESS_TOKEN=test-token\n"
        "CAIRN_NOTIFY_CONSOLE=true\n"
        "CAIRN_NOTIFY_MACOS=false\n"
        "CAIRN_FEISHU_WS_ENABLED=false\n",
        encoding="utf-8",
    )
    uni_path = tmp_path / "universe.yaml"
    uni_path.write_text(
        "defaults:\n  default_period: 1m\n  warmup_bars: 50\n"
        "markets:\n  US:\n    execution: auto\n    session: intraday\n"
        "    symbols:\n      - symbol: SNDK.US\n      - symbol: AAPL.US\n",
        encoding="utf-8",
    )
    strat_path = tmp_path / "strategies.yaml"
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    settings = CairnSettings(
        CAIRN_AUTH_MODE="legacy",
        LONGPORT_APP_KEY="test-key",
        LONGPORT_APP_SECRET="test-secret",
        LONGPORT_ACCESS_TOKEN="test-token",
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_NOTIFY_CONSOLE=True,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_FEISHU_WS_ENABLED=False,
    )
    db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, db)
    auth_svc = AuthService(env_path=env_path, settings=settings, state_db=db, store=store)
    rt_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
    )

    # Seed two intraday strategies + one D1 macro strategy
    rt_mgr.upsert_monitor_strategy(
        name="st_sndk_open_mom_1m",
        strategy_type="open_momentum_intraday",
        enabled=True,
        period="1m",
        symbols=["SNDK.US"],
        params={"opening_minutes": 15},
    )
    rt_mgr.upsert_monitor_strategy(
        name="st_aapl_ema_1m",
        strategy_type="ema_cross",
        enabled=True,
        period="1m",
        symbols=["AAPL.US"],
        params={"fast_period": 9, "slow_period": 21},
    )
    rt_mgr.upsert_monitor_strategy(
        name="st_macro_d1",
        strategy_type="macro_all_weather",
        enabled=True,
        period="day",
        symbols=["159915.SZ"],
        params={},
    )

    # Stub WS SDK config and QuoteHub.run so the monitor runs purely offline in-memory
    async def _fake_build_ws_sdk_config(**_kwargs: Any):
        return MagicMock(), None

    hub_runs: list[list[str]] = []

    async def _fake_hub_run(self: QuoteHub, duration_seconds: float | None = None) -> None:
        hub_runs.append([s.name for s, _, _ in self.strategies])
        await self._stop_event.wait()

    monkeypatch.setattr(auth_svc, "build_ws_sdk_config", _fake_build_ws_sdk_config)
    monkeypatch.setattr(QuoteHub, "run", _fake_hub_run)

    # Simulate an independent Feishu WS bot already running
    fake_ws_bot = MagicMock()
    fake_ws_bot.router = SimpleNamespace(dispatcher=rt_mgr.build_dispatcher())
    rt_mgr._ws_bot = fake_ws_bot

    app = create_app(
        settings=settings,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
        env_path=env_path,
        dist_dir=tmp_path / "no_dist",
        auth_service=auth_svc,
        runtime_manager=rt_mgr,
    )

    with TestClient(app) as client:
        # 1. Start monitor -> runs both intraday strategies
        r_start = client.post("/api/monitor/start", json={"start_feishu_ws": False})
        assert r_start.status_code == 200
        assert r_start.json()["monitor_running"] is True
        assert sorted(hub_runs[-1]) == ["st_aapl_ema_1m", "st_sndk_open_mom_1m"]

        # 2. Toggling a D1 strategy must NOT trigger a QuoteHub reload
        r_d1 = client.post(
            "/api/monitor/strategies",
            json={
                "name": "st_macro_d1",
                "type": "macro_all_weather",
                "enabled": False,
                "period": "day",
                "symbols": ["159915.SZ"],
                "params": {},
                "channels": [],
                "buy_only": False,
            },
        )
        assert r_d1.status_code == 200
        assert r_d1.json()["monitor_sync"]["action"] == "unchanged"
        assert len(hub_runs) == 1

        # 3. Disabling 1 of 2 intraday strategies -> hot-reloads QuoteHub with only st_aapl_ema_1m
        r_dis1 = client.post(
            "/api/monitor/strategies",
            json={
                "name": "st_sndk_open_mom_1m",
                "type": "open_momentum_intraday",
                "enabled": False,
                "period": "1m",
                "symbols": ["SNDK.US"],
                "params": {"opening_minutes": 15},
                "channels": [],
                "buy_only": False,
            },
        )
        assert r_dis1.status_code == 200
        assert r_dis1.json()["monitor_sync"]["action"] == "reloaded"
        assert r_dis1.json()["runtime"]["monitor_running"] is True
        assert hub_runs[-1] == ["st_aapl_ema_1m"]
        # Independent Feishu WS bot must remain untouched!
        fake_ws_bot.stop.assert_not_called()

        # 4. Toggling channel refreshes live dispatcher in-place
        assert any(n.channel_key == "console" for n in rt_mgr._hub.dispatcher.notifiers)  # type: ignore[union-attr]
        r_ch = client.post("/api/channels/console/toggle", json={"enabled": False})
        assert r_ch.status_code == 200
        assert not any(n.channel_key == "console" for n in rt_mgr._hub.dispatcher.notifiers)  # type: ignore[union-attr]

        # 5. Deleting the last active intraday strategy -> auto-stops QuoteHub & keeps Feishu WS bot alive
        r_del = client.delete("/api/monitor/strategies/st_aapl_ema_1m")
        assert r_del.status_code == 200
        assert r_del.json()["monitor_sync"]["action"] == "stopped"
        assert r_del.json()["runtime"]["monitor_running"] is False
        assert not rt_mgr.lock_path.exists()
        fake_ws_bot.stop.assert_not_called()

        # 6. Restart with 1 strategy, then POST /api/monitor/stop keeps Feishu WS bot alive
        r_reenable = client.post(
            "/api/monitor/strategies",
            json={
                "name": "st_sndk_open_mom_1m",
                "type": "open_momentum_intraday",
                "enabled": True,
                "period": "1m",
                "symbols": ["SNDK.US"],
                "params": {"opening_minutes": 15},
                "channels": [],
                "buy_only": False,
            },
        )
        assert r_reenable.status_code == 200
        assert r_reenable.json()["monitor_sync"]["action"] == "none"  # does not auto-start stopped monitor

        r_start2 = client.post("/api/monitor/start", json={"start_feishu_ws": False})
        assert r_start2.status_code == 200
        assert r_start2.json()["monitor_running"] is True

        r_stop = client.post("/api/monitor/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["monitor_running"] is False
        assert r_stop.json()["feishu_ws_running"] is True
        fake_ws_bot.stop.assert_not_called()
