"""Pre-trade risk guardrails with hard CN market block and US extended-hours/fractional checks."""

from __future__ import annotations

from dataclasses import dataclass

from cairn.core.models import Market, OrderIntent


@dataclass
class RiskConfig:
    max_order_notional: float = 10_000.0
    max_order_notional_hkd: float = 80_000.0
    max_orders_per_day: int = 20
    max_daily_loss_pct: float = 3.0


@dataclass
class RiskDecision:
    approved: bool
    reason: str = "OK"


class RiskManager:
    def __init__(self, config: RiskConfig | None = None) -> None:
        self.config = config or RiskConfig()
        self.daily_order_count: int = 0
        self.kill_switch_triggered: bool = False

    def check(self, intent: OrderIntent, ref_price: float | None = None) -> RiskDecision:
        if self.kill_switch_triggered:
            return RiskDecision(False, "风控熔断已激活（Kill Switch），拒绝新订单")

        # HARD GUARDRAIL: Longbridge OpenAPI does NOT support A-share trading
        if intent.market == Market.CN or intent.symbol.upper().endswith((".SH", ".SZ")):
            return RiskDecision(
                False,
                f"A 股标的 {intent.symbol} 硬锁定为 SIGNAL_ONLY，禁止向长桥下发实盘/模拟盘订单",
            )

        if intent.quantity <= 0:
            return RiskDecision(False, "委托数量必须大于 0")

        if self.daily_order_count >= self.config.max_orders_per_day:
            return RiskDecision(
                False,
                f"超出当日最大下单次数上限 ({self.config.max_orders_per_day})",
            )

        # US market compliance guardrails
        if intent.market == Market.US:
            if intent.outside_rth in ("ANY_TIME", "OVERNIGHT") and intent.order_type == "MO":
                return RiskDecision(
                    False,
                    "美股盘前/盘后/夜盘不支持市价单 (MO)，必须改用限价单 (LO)",
                )
            if intent.is_fractional and intent.outside_rth != "RTH_ONLY":
                return RiskDecision(
                    False,
                    "美股碎股订单仅支持常规时段，outside_rth 必须设为 RTH_ONLY（防 603200）",
                )

        price = intent.price or ref_price
        if price is not None and price > 0:
            notional = intent.quantity * price
            cap = (
                self.config.max_order_notional_hkd
                if intent.market == Market.HK
                else self.config.max_order_notional
            )
            if notional > cap:
                return RiskDecision(
                    False,
                    f"单笔金额 {notional:.2f} 超过风控上限 {cap:.2f}",
                )

        return RiskDecision(True, "OK")

    def record_order_submitted(self) -> None:
        self.daily_order_count += 1

    def trigger_kill_switch(self) -> None:
        self.kill_switch_triggered = True
