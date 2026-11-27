"""OMS Order Manager for HK/US markets with idempotent client_request_id and trade rate limiting."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from longbridge.openapi import (
    AsyncTradeContext,
    OrderSide,
    OrderType,
    OutsideRTH,
    TimeInForceType,
    TopicType,
)

from cairn.core.models import ExecutionMode, Market, OrderIntent, SignalSide
from cairn.data.quota import AsyncSlidingWindowLimiter, StateDatabase, make_trade_api_limiter
from cairn.execution.risk import RiskManager

ORDER_TYPE_MAP: dict[str, Any] = {
    "LO": OrderType.LO,
    "MO": OrderType.MO,
    "ELO": OrderType.ELO,
    "LIT": OrderType.LIT,
    "MIT": OrderType.MIT,
}

OUTSIDE_RTH_MAP: dict[str, Any] = {
    "RTH_ONLY": OutsideRTH.RTHOnly,
    "ANY_TIME": OutsideRTH.AnyTime,
    "OVERNIGHT": OutsideRTH.Overnight,
}


class OrderManager:
    """Handles HK/US order submission, available_quantity close-safety, and TradePush tracking."""

    def __init__(
        self,
        mode: ExecutionMode,
        risk_manager: RiskManager,
        state_db: StateDatabase,
        trade_ctx: AsyncTradeContext | None = None,
        limiter: AsyncSlidingWindowLimiter | None = None,
    ) -> None:
        self.mode = mode
        self.risk_manager = risk_manager
        self.state_db = state_db
        self.trade_ctx = trade_ctx
        self.limiter = limiter or make_trade_api_limiter()

    async def start_trade_push(self, on_order_event: Any | None = None) -> None:
        if self.trade_ctx is None or self.mode == ExecutionMode.SIGNAL_ONLY:
            return
        if on_order_event is not None:
            self.trade_ctx.set_on_order_changed(on_order_event)
        await self.trade_ctx.subscribe([TopicType.Private])

    async def get_available_position_qty(self, symbol: str) -> int:
        """Query `available_quantity` (not `quantity`) before selling to prevent accidental shorts."""
        if self.trade_ctx is None:
            return 0
        resp = await self.trade_ctx.stock_positions([symbol.upper()])
        for ch in getattr(resp, "channels", []):
            for pos in getattr(ch, "positions", []):
                if pos.symbol.upper() == symbol.upper():
                    return int(Decimal(str(pos.available_quantity)))
        return 0

    async def submit(self, intent: OrderIntent, ref_price: float | None = None) -> dict[str, Any]:
        req_id = intent.client_request_id or str(uuid.uuid4())
        decision = self.risk_manager.check(intent, ref_price=ref_price)
        if not decision.approved:
            self.state_db.log_order(
                client_request_id=req_id,
                order_id=None,
                mode=self.mode.value,
                symbol=intent.symbol,
                market=intent.market.value,
                side=intent.side.value,
                quantity=intent.quantity,
                price=intent.price,
                order_type=intent.order_type,
                status="RISK_REJECTED",
                message=decision.reason,
            )
            return {"accepted": False, "status": "RISK_REJECTED", "reason": decision.reason}

        if self.mode == ExecutionMode.SIGNAL_ONLY or self.trade_ctx is None:
            self.state_db.log_order(
                client_request_id=req_id,
                order_id=None,
                mode=ExecutionMode.SIGNAL_ONLY.value,
                symbol=intent.symbol,
                market=intent.market.value,
                side=intent.side.value,
                quantity=intent.quantity,
                price=intent.price,
                order_type=intent.order_type,
                status="SIGNAL_ONLY_SKIPPED",
                message="当前为 SIGNAL_ONLY 模式，未发送真实委托",
            )
            return {"accepted": False, "status": "SIGNAL_ONLY_SKIPPED", "reason": "SIGNAL_ONLY"}

        qty = intent.quantity
        # Close-position safety: never sell more than available_quantity
        if intent.side == SignalSide.SELL:
            avail = await self.get_available_position_qty(intent.symbol)
            if avail <= 0:
                msg = f"可用持仓 available_quantity=0，拒绝卖出 {intent.symbol} 以防误开空仓"
                self.state_db.log_order(
                    client_request_id=req_id,
                    order_id=None,
                    mode=self.mode.value,
                    symbol=intent.symbol,
                    market=intent.market.value,
                    side=intent.side.value,
                    quantity=qty,
                    price=intent.price,
                    order_type=intent.order_type,
                    status="NO_AVAILABLE_QTY",
                    message=msg,
                )
                return {"accepted": False, "status": "NO_AVAILABLE_QTY", "reason": msg}
            qty = min(qty, avail)

        await self.limiter.acquire()
        lb_side = OrderSide.Buy if intent.side == SignalSide.BUY else OrderSide.Sell
        lb_type = ORDER_TYPE_MAP.get(intent.order_type.upper(), OrderType.LO)
        lb_rth = OUTSIDE_RTH_MAP.get(intent.outside_rth, OutsideRTH.RTHOnly) if intent.market == Market.US else None

        resp = await self.trade_ctx.submit_order(
            symbol=intent.symbol.upper(),
            order_type=lb_type,
            side=lb_side,
            submitted_quantity=Decimal(qty),
            time_in_force=TimeInForceType.Day,
            submitted_price=Decimal(str(intent.price)) if intent.price is not None else None,
            outside_rth=lb_rth,
            remark=f"cairn:{intent.strategy}"[:64],
            client_request_id=req_id,
        )
        self.risk_manager.record_order_submitted()
        order_id = str(getattr(resp, "order_id", ""))
        self.state_db.log_order(
            client_request_id=req_id,
            order_id=order_id,
            mode=self.mode.value,
            symbol=intent.symbol,
            market=intent.market.value,
            side=intent.side.value,
            quantity=qty,
            price=intent.price,
            order_type=intent.order_type,
            status="SUBMITTED",
            message=intent.reason,
        )
        return {"accepted": True, "status": "SUBMITTED", "order_id": order_id, "quantity": qty}
