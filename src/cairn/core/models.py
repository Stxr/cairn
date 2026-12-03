"""Core domain models for Cairn (unified across HK, US, and CN markets)."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field


class Market(StrEnum):
    HK = "HK"
    US = "US"
    CN = "CN"

    @classmethod
    def from_symbol(cls, symbol: str) -> Market:
        suffix = symbol.upper().rsplit(".", maxsplit=1)[-1]
        if suffix == "HK":
            return cls.HK
        if suffix == "US":
            return cls.US
        if suffix in ("SH", "SZ"):
            return cls.CN
        raise ValueError(f"Unsupported market suffix in symbol: {symbol}")


MARKET_TIMEZONES: dict[Market, ZoneInfo] = {
    Market.HK: ZoneInfo("Asia/Hong_Kong"),
    Market.CN: ZoneInfo("Asia/Shanghai"),
    Market.US: ZoneInfo("America/New_York"),
}


def normalize_volume(market: Market, raw_volume: int) -> int:
    """Normalize Longbridge volume to shares.

    Live-verified behavior: Longbridge returns CN A-share volume in lots (100 shares/lot),
    while HK and US volumes are returned in shares.
    """
    if market == Market.CN:
        return int(raw_volume) * 100
    return int(raw_volume)


class Period(StrEnum):
    MIN_1 = "1m"
    MIN_5 = "5m"
    MIN_15 = "15m"
    MIN_30 = "30m"
    MIN_60 = "1h"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"

    @property
    def is_intraday(self) -> bool:
        return self in (
            Period.MIN_1,
            Period.MIN_5,
            Period.MIN_15,
            Period.MIN_30,
            Period.MIN_60,
        )


class TradeSessionFilter(StrEnum):
    INTRADAY = "intraday"
    ALL = "all"


class ExecutionMode(StrEnum):
    SIGNAL_ONLY = "signal_only"
    PAPER = "paper"
    LIVE = "live"


class SignalSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class AdjustMode(StrEnum):
    NONE = "none"
    FORWARD = "forward"


class Bar(BaseModel):
    """Unified OHLCV bar across HK, US, and CN.

    Notes:
    - `timestamp` is always timezone-aware UTC (bar open time).
    - `volume` is normalized to **shares** (for CN A-shares, Longbridge returns
      volume in lots of 100 shares; Cairn normalizes `volume = raw_volume * 100`
      while preserving `raw_volume` for auditing).
    - Raw persisted bars are always unadjusted (`NoAdjust`); adjustments are
      applied dynamically via corporate actions so historical caches stay immutable.
    """

    symbol: str
    market: Market
    period: Period
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    raw_volume: int
    turnover: float
    session: str = "Intraday"

    def model_post_init(self, __context: Any) -> None:
        if self.timestamp.tzinfo is None:
            self.timestamp = self.timestamp.replace(tzinfo=timezone.utc)
        else:
            self.timestamp = self.timestamp.astimezone(timezone.utc)


class SecurityStatic(BaseModel):
    symbol: str
    market: Market
    name_zh: str = ""
    name_en: str = ""
    currency: str = "HKD"
    lot_size: int = 1
    exchange: str = ""
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CorpAction(BaseModel):
    """Dividend / split event used for dynamic forward price adjustment."""

    symbol: str
    ex_date: str  # YYYY-MM-DD
    cash_dividend: float = 0.0  # per share cash dividend
    split_ratio: float = 1.0  # e.g. 2.0 for 2-for-1 split, 0.1 for 1-for-10 reverse split
    source: str = "longbridge"


class Signal(BaseModel):
    signal_id: str
    strategy: str
    strategy_display_name: str = ""
    symbol: str
    market: Market
    period: Period
    side: SignalSide
    price: float
    timestamp: datetime
    reason: str
    strength: float = 1.0
    indicators: dict[str, float | str] = Field(default_factory=dict)
    suggested_qty: int | None = None
    target_weight: float | None = Field(default=None, ge=0.0, le=1.0)


class OrderIntent(BaseModel):
    client_request_id: str
    symbol: str
    market: Market
    side: SignalSide
    quantity: int
    price: float | None = None
    order_type: str = "LO"  # LO | MO | LIT | MIT
    outside_rth: str = "RTH_ONLY"  # RTH_ONLY | ANY_TIME | OVERNIGHT
    is_fractional: bool = False
    strategy: str = ""
    reason: str = ""


class Fill(BaseModel):
    fill_id: str
    symbol: str
    market: Market
    side: SignalSide
    quantity: int
    price: float
    commission: float
    stamp_duty: float = 0.0
    slippage_cost: float = 0.0
    timestamp: datetime
    strategy: str = ""
    reason: str = ""

    @property
    def total_fee(self) -> float:
        return self.commission + self.stamp_duty


class Position(BaseModel):
    symbol: str
    market: Market
    quantity: int = 0
    available_quantity: int = 0  # Matters for CN T+1 (today's buys aren't sellable until T+1)
    avg_cost: float = 0.0
    last_price: float = 0.0
    last_buy_trade_date: str | None = None  # YYYY-MM-DD in local market tz

    @property
    def market_value(self) -> float:
        return self.quantity * self.last_price

    @property
    def unrealized_pnl(self) -> float:
        if self.quantity == 0:
            return 0.0
        return (self.last_price - self.avg_cost) * self.quantity
