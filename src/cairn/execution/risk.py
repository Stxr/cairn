"""Pre-trade risk guardrails with hard CN market block and US extended-hours/fractional checks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from cairn.core.models import (
    Market,
    OrderIntent,
    classify_us_session,
    is_us_maintenance_window,
    resolve_trading_date_str,
)


@dataclass
class RiskConfig:
    max_order_notional: float = 10_000.0
    max_order_notional_hkd: float = 80_000.0
    max_overnight_order_notional: float = 3_000.0
    max_orders_per_day: int = 20
    max_daily_loss_pct: float = 3.0
    block_us_maintenance_window: bool = True


@dataclass
class RiskDecision:
    approved: bool
    reason: str = "OK"


class RiskManager:
    def __init__(self, config: RiskConfig | None = None) -> None:
        self.config = config or RiskConfig()
        self.daily_order_count: int = 0
        self._daily_count_date: str | None = None
        self.kill_switch_triggered: bool = False

    def _roll_daily_counter_if_needed(self, market: Market, now_utc: datetime | None) -> None:
        if now_utc is None:
            return
        td = resolve_trading_date_str(now_utc, market)
        if self._daily_count_date is None:
            self._daily_count_date = td
        elif td != self._daily_count_date:
            self.daily_order_count = 0
            self._daily_count_date = td

    def check(
        self,
        intent: OrderIntent,
        ref_price: float | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> RiskDecision:
        if self.kill_switch_triggered:
            return RiskDecision(False, "风控熔断已激活（Kill Switch），拒绝新订单")

        self._roll_daily_counter_if_needed(intent.market, now_utc)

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

        # US market compliance & 23/5 extended-hours guardrails
        is_overnight_order = False
        if intent.market == Market.US:
            rth_mode = (intent.outside_rth or "RTH_ONLY").upper()
            if rth_mode in ("ANY_TIME", "OVERNIGHT") and intent.order_type == "MO":
                return RiskDecision(
                    False,
                    "美股盘前/盘后/夜盘不支持市价单 (MO)，必须改用限价单 (LO)",
                )
            if intent.is_fractional and rth_mode != "RTH_ONLY":
                return RiskDecision(
                    False,
                    "美股碎股订单仅支持常规时段，outside_rth 必须设为 RTH_ONLY（防 603200）",
                )
            if (
                now_utc is not None
                and self.config.block_us_maintenance_window
                and rth_mode == "OVERNIGHT"
                and is_us_maintenance_window(now_utc)
            ):
                return RiskDecision(
                    False,
                    "当前处于美股 23/5 每日维护/周末休市窗口（美东 20:00–21:00 或周末），拒绝夜盘委托",
                )
            is_overnight_order = rth_mode == "OVERNIGHT" or (
                rth_mode == "ANY_TIME"
                and now_utc is not None
                and classify_us_session(now_utc) == "Overnight"
            )

        price = intent.price or ref_price
        if price is not None and price > 0:
            notional = intent.quantity * price
            if intent.market == Market.HK:
                cap = self.config.max_order_notional_hkd
            elif is_overnight_order:
                cap = min(self.config.max_order_notional, self.config.max_overnight_order_notional)
            else:
                cap = self.config.max_order_notional
            if notional > cap:
                label = "美股夜盘单笔金额" if is_overnight_order else "单笔金额"
                return RiskDecision(
                    False,
                    f"{label} {notional:.2f} 超过风控上限 {cap:.2f}",
                )

        return RiskDecision(True, "OK")

    def record_order_submitted(
        self,
        *,
        market: Market = Market.US,
        now_utc: datetime | None = None,
    ) -> None:
        self._roll_daily_counter_if_needed(market, now_utc)
        self.daily_order_count += 1

    def trigger_kill_switch(self) -> None:
        self.kill_switch_triggered = True
