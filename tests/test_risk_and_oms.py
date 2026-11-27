"""Unit tests for RiskManager, CN hard order block, US compliance checks, and OAuth paper safety."""

from __future__ import annotations

from pathlib import Path

import pytest

from cairn.broker.auth import validate_execution_auth_safety
from cairn.core.config import CairnSettings
from cairn.core.models import ExecutionMode, Market, OrderIntent, SignalSide
from cairn.data.quota import StateDatabase
from cairn.execution.oms import OrderManager
from cairn.execution.risk import RiskConfig, RiskManager


def test_risk_hard_blocks_cn_orders() -> None:
    rm = RiskManager(RiskConfig(max_order_notional=1_000_000.0))
    intent = OrderIntent(
        client_request_id="req-cn-1",
        symbol="600519.SH",
        market=Market.CN,
        side=SignalSide.BUY,
        quantity=100,
        price=1470.0,
    )
    dec = rm.check(intent)
    assert not dec.approved
    assert "SIGNAL_ONLY" in dec.reason


def test_risk_us_extended_mo_and_fractional_rth() -> None:
    rm = RiskManager(RiskConfig(max_order_notional=50_000.0))

    # Extended-hours Market Order rejected
    mo_pre = OrderIntent(
        client_request_id="req-us-1",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=10,
        order_type="MO",
        outside_rth="ANY_TIME",
    )
    assert not rm.check(mo_pre, ref_price=200.0).approved

    # Fractional shares outside RTH rejected
    frac_ext = OrderIntent(
        client_request_id="req-us-2",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=1,
        price=200.0,
        order_type="LO",
        outside_rth="ANY_TIME",
        is_fractional=True,
    )
    assert not rm.check(frac_ext).approved

    # Regular-hours Limit Order approved
    good = OrderIntent(
        client_request_id="req-us-3",
        symbol="AAPL.US",
        market=Market.US,
        side=SignalSide.BUY,
        quantity=10,
        price=200.0,
        order_type="LO",
        outside_rth="RTH_ONLY",
    )
    assert rm.check(good).approved


def test_oauth_paper_mode_blocked() -> None:
    settings = CairnSettings(CAIRN_AUTH_MODE="oauth", CAIRN_EXECUTION_MODE=ExecutionMode.PAPER)
    with pytest.raises(RuntimeError, match="papertrading"):
        validate_execution_auth_safety(settings, ExecutionMode.PAPER)


async def test_oms_signal_only_never_sends_orders(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    oms = OrderManager(
        mode=ExecutionMode.SIGNAL_ONLY,
        risk_manager=RiskManager(),
        state_db=db,
        trade_ctx=None,
    )
    intent = OrderIntent(
        client_request_id="req-hk-1",
        symbol="700.HK",
        market=Market.HK,
        side=SignalSide.BUY,
        quantity=10,
        price=350.0,
    )
    res = await oms.submit(intent)
    assert res["accepted"] is False
    assert res["status"] == "SIGNAL_ONLY_SKIPPED"
