"""OMS Order Manager for HK/US markets with idempotent client_request_id and trade rate limiting."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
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

from cairn.core.models import ExecutionMode, Market, OrderIntent, Signal, SignalSide
from cairn.data.quota import AsyncSlidingWindowLimiter, StateDatabase, make_trade_api_limiter
from cairn.execution.risk import RiskManager


def _is_hk_etf(symbol: str) -> bool:
    code, _, suffix = symbol.upper().strip().partition(".")
    if suffix != "HK" or not code.isdigit():
        return False
    num = int(code)
    return (
        2800 <= num <= 2849
        or 3000 <= num <= 3199
        or 3400 <= num <= 3499
        or 7200 <= num <= 7399
        or 7500 <= num <= 7599
        or 7700 <= num <= 7799
        or 82800 <= num <= 83499
        or 87200 <= num <= 87799
    )


def _estimate_paper_fees(market: Market, symbol: str, side: SignalSide, qty: int, price: float) -> float:
    notional = qty * price
    if market == Market.HK:
        comm = notional * 0.0003 + 15.0
        stamp = 0.0 if _is_hk_etf(symbol) else notional * 0.001
        return round(comm + stamp, 4)
    if market == Market.CN:
        comm = max(notional * 0.00025, 5.0)
        code = symbol.upper().partition(".")[0]
        is_etf = code.startswith(("51", "56", "58", "15", "16"))
        stamp = 0.0 if (is_etf or side == SignalSide.BUY) else notional * 0.0005
        return round(comm + stamp, 4)
    # US: zero commission + $0.0049/share platform fee (min $0.99)
    return round(max(qty * 0.0049, 0.99), 4)


def _round_limit_price(
    market: Market,
    price: float,
    side: SignalSide,
    *,
    outside_rth: str = "RTH_ONLY",
) -> float:
    """Apply marketable limit buffer (+0.3% RTH / +0.5% US extended-hours) and align tick size."""
    buf_pct = 0.005 if (market == Market.US and outside_rth.upper() in ("ANY_TIME", "OVERNIGHT")) else 0.003
    buffered = price * (1.0 + buf_pct if side == SignalSide.BUY else 1.0 - buf_pct)
    if market == Market.HK:
        # HKEX main-board tick ladder (updated for HKEX Phase-1 minimum spread reduction)
        if buffered < 0.25:
            tick = 0.001
        elif buffered < 0.50:
            tick = 0.005
        elif buffered < 20.0:
            tick = 0.01
        elif buffered < 50.0:
            tick = 0.02
        elif buffered < 100.0:
            tick = 0.05
        elif buffered < 200.0:
            tick = 0.10
        elif buffered < 500.0:
            tick = 0.20
        elif buffered < 1000.0:
            tick = 0.50
        else:
            tick = 1.00
        return round(round(buffered / tick) * tick, 3)
    return round(max(buffered, 0.01), 2)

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
        shadow_only: bool = False,
        us_outside_rth: str = "RTH_ONLY",
    ) -> None:
        self.mode = mode
        self.risk_manager = risk_manager
        self.state_db = state_db
        self.trade_ctx = trade_ctx
        self.limiter = limiter or make_trade_api_limiter()
        self.shadow_only = bool(shadow_only)
        rth_norm = (us_outside_rth or "RTH_ONLY").upper().strip()
        self.us_outside_rth = rth_norm if rth_norm in OUTSIDE_RTH_MAP else "RTH_ONLY"

    async def start_trade_push(self, on_order_event: Any | None = None) -> None:
        if self.trade_ctx is None or self.mode == ExecutionMode.SIGNAL_ONLY or self.shadow_only:
            return
        if on_order_event is not None:
            self.trade_ctx.set_on_order_changed(on_order_event)
        await self.trade_ctx.subscribe([TopicType.Private])

    async def get_position_qtys(self, symbol: str) -> tuple[int, int]:
        """Return `(available_quantity, total_quantity)` from broker in a single RPC."""
        if self.trade_ctx is None:
            return 0, 0
        resp = await self.trade_ctx.stock_positions([symbol.upper()])
        for ch in getattr(resp, "channels", []):
            for pos in getattr(ch, "positions", []):
                if pos.symbol.upper() == symbol.upper():
                    return (
                        int(Decimal(str(pos.available_quantity))),
                        int(Decimal(str(pos.quantity))),
                    )
        return 0, 0

    async def get_available_position_qty(self, symbol: str) -> int:
        """Query `available_quantity` (not `quantity`) before selling to prevent accidental shorts."""
        avail, _ = await self.get_position_qtys(symbol)
        return avail

    async def get_total_position_qty(self, symbol: str) -> int:
        """Query total `quantity` held to avoid duplicate BUY orders on an open position."""
        _, total = await self.get_position_qtys(symbol)
        return total

    def _reconcile_missing_broker_position(
        self,
        *,
        sig: Signal,
        ref_price: float,
        req_id: str,
    ) -> dict[str, Any] | None:
        """Close out stale local shadow paper position when broker confirms 0 total shares."""
        sym = sig.symbol.upper()
        local_pos = self.state_db.get_paper_position(sig.strategy, sym)
        local_qty = int(local_pos["quantity"]) if local_pos else 0
        if local_qty <= 0:
            return None
        ccy = "HKD" if sig.market == Market.HK else ("CNY" if sig.market == Market.CN else "USD")
        est_fee = _estimate_paper_fees(sig.market, sym, SignalSide.SELL, local_qty, ref_price)
        return self.state_db.record_paper_ledger_trade(
            trade_id=f"reconcile:{req_id}",
            strategy=sig.strategy,
            symbol=sym,
            market=sig.market.value,
            currency=ccy,
            side=SignalSide.SELL.value,
            quantity=local_qty,
            fill_price=ref_price,
            fees=est_fee,
            broker_order_id=None,
            broker_status="RECONCILED_ZERO_AT_BROKER",
            reason=f"券商账户持仓已为 0，自动核销本地影子持仓（触发信号：{sig.reason}）",
            executed_at=sig.timestamp.isoformat(),
        )

    async def verify_paper_channel(self) -> None:
        """Defense-in-depth check ensuring PAPER mode never accidentally connects to a live channel."""
        if self.mode != ExecutionMode.PAPER or self.trade_ctx is None:
            return
        resp = await self.trade_ctx.stock_positions()
        for ch in getattr(resp, "channels", []):
            ch_name = str(getattr(ch, "account_channel", "") or "").lower()
            if ch_name and "paper" not in ch_name:
                raise RuntimeError(
                    f"安全拦截：PAPER 模式下检测到非模拟账户通道 '{ch_name}'，拒绝下单！"
                )

    async def submit_signal(
        self,
        sig: Signal,
        *,
        budget_usd: float = 5_000.0,
        budget_hkd: float = 35_000.0,
    ) -> dict[str, Any]:
        """Convert a strategy Signal into a risk-checked, lot-rounded marketable LO OrderIntent and submit."""
        sym = sig.symbol.upper()
        market = sig.market
        if self.mode == ExecutionMode.SIGNAL_ONLY:
            return {"accepted": False, "status": "SIGNAL_ONLY_SKIPPED", "reason": "SIGNAL_ONLY"}

        if market == Market.CN or sym.endswith((".SH", ".SZ")):
            return {"accepted": False, "status": "CN_BLOCKED", "reason": f"A 股 {sym} 禁止下单"}

        ref_price = float(sig.price)
        if ref_price <= 0:
            return {"accepted": False, "status": "INVALID_PRICE", "reason": f"无效参考价 {ref_price}"}

        eff_rth = self.us_outside_rth if market == Market.US else "RTH_ONLY"
        limit_px = _round_limit_price(market, ref_price, sig.side, outside_rth=eff_rth)
        req_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"cairn:{self.mode.value}:{sig.strategy}:{sym}:{sig.side.value}:{sig.timestamp.strftime('%Y%m%d%H%M')}",
            )
        )

        # Shadow-only isolation: record strategy P&L strictly in local SQLite without submitting broker orders
        if self.mode == ExecutionMode.PAPER and self.shadow_only:
            ccy = "HKD" if market == Market.HK else "USD"
            local_pos = self.state_db.get_paper_position(sig.strategy, sym)
            local_qty = int(local_pos["quantity"]) if local_pos else 0
            if sig.side == SignalSide.BUY:
                if local_qty > 0:
                    return {
                        "accepted": False,
                        "status": "SHADOW_ALREADY_HOLDING",
                        "reason": f"影子账本已持有 {sym} ({local_qty} 股)，跳过重复买入",
                    }
                budget = budget_hkd if market == Market.HK else budget_usd
                if market == Market.HK:
                    static = self.state_db.get_static(sym)
                    lot_size = int(static.lot_size) if static and static.lot_size > 0 else 100
                    qty = (int(budget // limit_px) // lot_size) * lot_size
                    if qty <= 0:
                        qty = lot_size
                else:
                    qty = max(1, int(budget // limit_px))
            else:
                if local_qty <= 0:
                    return {
                        "accepted": False,
                        "status": "SHADOW_NO_QTY",
                        "reason": f"影子账本无持仓，跳过卖出 {sym}",
                    }
                qty = local_qty
            est_fee = _estimate_paper_fees(market, sym, sig.side, qty, ref_price)
            ledger = self.state_db.record_paper_ledger_trade(
                trade_id=req_id,
                strategy=sig.strategy,
                symbol=sym,
                market=market.value,
                currency=ccy,
                side=sig.side.value,
                quantity=qty,
                fill_price=ref_price,
                fees=est_fee,
                broker_order_id=None,
                broker_status="SHADOW_ONLY",
                reason=sig.reason,
                executed_at=sig.timestamp.isoformat(),
            )
            return {
                "accepted": False,
                "status": "SHADOW_ONLY",
                "quantity": qty,
                "reason": "仅记录到本地 SQLite 影子账本（未向长桥真实模拟盘下单）",
                "local_ledger": ledger,
            }

        if self.trade_ctx is None:
            return {"accepted": False, "status": "SIGNAL_ONLY_SKIPPED", "reason": "SIGNAL_ONLY"}

        if self.mode == ExecutionMode.PAPER:
            await self.verify_paper_channel()

        if sig.side == SignalSide.BUY:
            existing_qty = await self.get_total_position_qty(sym)
            budget = budget_hkd if market == Market.HK else budget_usd
            if market == Market.HK:
                static = self.state_db.get_static(sym)
                lot_size = int(static.lot_size) if static and static.lot_size > 0 else 100
                qty = (int(budget // limit_px) // lot_size) * lot_size
                if qty <= 0 and lot_size * limit_px <= self.risk_manager.config.max_order_notional_hkd:
                    qty = lot_size  # allow 1 minimum lot when within HK risk cap
            else:
                qty = int(budget // limit_px)
            if existing_qty > 0:
                res_hold: dict[str, Any] = {
                    "accepted": False,
                    "status": "ALREADY_HOLDING",
                    "reason": f"模拟/实盘账户已持有 {sym} ({existing_qty} 股)，跳过重复买入",
                }
                # Still record isolated per-strategy local shadow ledger if this strategy is flat
                if self.mode == ExecutionMode.PAPER and qty > 0:
                    local_pos = self.state_db.get_paper_position(sig.strategy, sym)
                    if not local_pos or int(local_pos["quantity"]) == 0:
                        ccy = "HKD" if market == Market.HK else "USD"
                        est_fee = _estimate_paper_fees(market, sym, sig.side, qty, ref_price)
                        res_hold["local_ledger"] = self.state_db.record_paper_ledger_trade(
                            trade_id=req_id,
                            strategy=sig.strategy,
                            symbol=sym,
                            market=market.value,
                            currency=ccy,
                            side=sig.side.value,
                            quantity=qty,
                            fill_price=ref_price,
                            fees=est_fee,
                            broker_order_id=None,
                            broker_status="ALREADY_HOLDING",
                            reason=sig.reason,
                            executed_at=sig.timestamp.isoformat(),
                        )
                return res_hold
            if qty <= 0:
                return {
                    "accepted": False,
                    "status": "QTY_ZERO",
                    "reason": f"预算 {budget:.0f} 不足以买入 1 手/股 {sym} @ {limit_px}",
                }
        else:
            avail, total = await self.get_position_qtys(sym)
            if avail <= 0:
                if total <= 0 and self.mode == ExecutionMode.PAPER:
                    reconciled = self._reconcile_missing_broker_position(
                        sig=sig,
                        ref_price=ref_price,
                        req_id=req_id,
                    )
                    if reconciled is not None:
                        return {
                            "accepted": False,
                            "status": "RECONCILED_NO_POSITION",
                            "reason": f"券商模拟盘持仓已为 0，已自动核销本地影子持仓 {sym}",
                            "broker_total_qty": 0,
                            "local_ledger": reconciled,
                        }
                reason = (
                    f"可用持仓为 0（总持仓 {total} 股被冻结/锁定），跳过卖出 {sym}"
                    if total > 0
                    else f"可用持仓为 0，跳过卖出 {sym}"
                )
                return {
                    "accepted": False,
                    "status": "NO_AVAILABLE_QTY",
                    "reason": reason,
                    "broker_total_qty": total,
                }
            qty = avail

        intent = OrderIntent(
            symbol=sym,
            market=market,
            side=sig.side,
            quantity=qty,
            price=limit_px,
            order_type="LO",
            outside_rth=eff_rth,
            is_fractional=False,
            client_request_id=req_id,
            strategy=sig.strategy,
            reason=sig.reason,
        )
        broker_res = await self.submit(intent, ref_price=ref_price)

        # Dual-write: also persist strategy-isolated shadow paper ledger into local SQLite
        if self.mode == ExecutionMode.PAPER:
            ccy = "HKD" if market == Market.HK else ("CNY" if market == Market.CN else "USD")
            local_pos = self.state_db.get_paper_position(sig.strategy, sym)
            local_qty = int(local_pos["quantity"]) if local_pos else 0
            ledger_qty = 0
            if sig.side == SignalSide.BUY and local_qty == 0 and broker_res.get("accepted"):
                ledger_qty = int(broker_res.get("quantity") or qty)
            elif sig.side == SignalSide.SELL and local_qty > 0:
                ledger_qty = local_qty

            if ledger_qty > 0:
                est_fee = _estimate_paper_fees(market, sym, sig.side, ledger_qty, ref_price)
                broker_res["local_ledger"] = self.state_db.record_paper_ledger_trade(
                    trade_id=req_id,
                    strategy=sig.strategy,
                    symbol=sym,
                    market=market.value,
                    currency=ccy,
                    side=sig.side.value,
                    quantity=ledger_qty,
                    fill_price=ref_price,
                    fees=est_fee,
                    broker_order_id=broker_res.get("order_id"),
                    broker_status=str(broker_res.get("status", "")),
                    reason=sig.reason,
                    executed_at=sig.timestamp.isoformat(),
                )
        return broker_res

    async def submit(self, intent: OrderIntent, ref_price: float | None = None) -> dict[str, Any]:
        req_id = intent.client_request_id or str(uuid.uuid4())
        now_utc = datetime.now(timezone.utc)
        decision = self.risk_manager.check(intent, ref_price=ref_price, now_utc=now_utc)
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
        self.risk_manager.record_order_submitted(market=intent.market, now_utc=now_utc)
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
