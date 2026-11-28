"""Market-specific trading rules for HK, US, and CN backtesting & order sizing."""

from __future__ import annotations

from dataclasses import dataclass

from cairn.core.models import Market, SignalSide


@dataclass(frozen=True)
class MarketRule:
    market: Market
    t_plus_one: bool
    default_lot_size: int
    slippage_bps: float
    commission_rate: float
    min_commission: float
    sell_stamp_duty_rate: float
    buy_stamp_duty_rate: float
    platform_fee_per_order: float
    platform_fee_per_share: float
    min_platform_fee: float
    price_limit_pct: float | None = None  # None for HK/US; 0.10 or 0.20 for CN

    def round_quantity(self, raw_qty: int, lot_size: int | None = None) -> int:
        lot = lot_size or self.default_lot_size
        if lot <= 1:
            return max(int(raw_qty), 0)
        return max((int(raw_qty) // lot) * lot, 0)

    def calc_fees(self, side: SignalSide, quantity: int, price: float) -> tuple[float, float]:
        """Returns (commission_plus_platform, stamp_duty)."""
        notional = quantity * price
        comm = max(notional * self.commission_rate, self.min_commission)
        if self.platform_fee_per_share > 0:
            plat = max(quantity * self.platform_fee_per_share, self.min_platform_fee)
        else:
            plat = self.platform_fee_per_order
        stamp = notional * (
            self.sell_stamp_duty_rate if side == SignalSide.SELL else self.buy_stamp_duty_rate
        )
        return (round(comm + plat, 4), round(stamp, 4))

    def apply_slippage(self, side: SignalSide, price: float) -> float:
        factor = self.slippage_bps / 10_000.0
        if side == SignalSide.BUY:
            return price * (1.0 + factor)
        return price * (1.0 - factor)


def get_market_rule(market: Market, symbol: str = "", slippage_bps: float = 2.0) -> MarketRule:
    if market == Market.CN:
        # ChiNext (300/301), STAR (688), and STAR ETFs (588) have 20% daily limit; main board 10%.
        # CN ETFs (51/56/58 on SH, 15/16 on SZ) are exempt from stamp duty.
        sym_up = symbol.upper().strip()
        code, _, suffix = sym_up.partition(".")
        is_etf = (suffix == "SH" and code.startswith(("51", "56", "58"))) or (
            suffix == "SZ" and code.startswith(("15", "16"))
        )
        limit_pct = 0.20 if code.startswith(("300", "301", "688", "588")) else 0.10
        return MarketRule(
            market=Market.CN,
            t_plus_one=True,
            default_lot_size=100,
            slippage_bps=slippage_bps,
            commission_rate=0.00025,
            min_commission=5.0,
            sell_stamp_duty_rate=0.0 if is_etf else 0.0005,  # ETFs exempt; A-shares 0.05% sell-side
            buy_stamp_duty_rate=0.0,
            platform_fee_per_order=0.0,
            platform_fee_per_share=0.0,
            min_platform_fee=0.0,
            price_limit_pct=limit_pct,
        )

    if market == Market.HK:
        return MarketRule(
            market=Market.HK,
            t_plus_one=False,
            default_lot_size=100,
            slippage_bps=slippage_bps,
            commission_rate=0.0003,
            min_commission=0.0,
            sell_stamp_duty_rate=0.001,  # HK stamp duty 0.1% both sides
            buy_stamp_duty_rate=0.001,
            platform_fee_per_order=15.0,  # Longbridge HK platform fee 15 HKD/order
            platform_fee_per_share=0.0,
            min_platform_fee=0.0,
            price_limit_pct=None,
        )

    # US market
    return MarketRule(
        market=Market.US,
        t_plus_one=False,
        default_lot_size=1,
        slippage_bps=slippage_bps,
        commission_rate=0.0,  # Longbridge US zero-commission promo + platform fee
        min_commission=0.0,
        sell_stamp_duty_rate=0.0,
        buy_stamp_duty_rate=0.0,
        platform_fee_per_order=0.0,
        platform_fee_per_share=0.0049,
        min_platform_fee=0.99,
        price_limit_pct=None,
    )
