"""Core domain models for Cairn (unified across HK, US, and CN markets)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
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

# Canonical bar session names emitted by Longbridge TradeSession enum
CANONICAL_BAR_SESSIONS: frozenset[str] = frozenset({"Intraday", "Pre", "Post", "Overnight"})
US_EXTENDED_SESSIONS: frozenset[str] = frozenset({"Pre", "Post", "Overnight"})


def normalize_bar_session(raw: str | None) -> str:
    """Normalize bar session tags (e.g. 'TradeSession.Overnight', 'pre') to canonical form."""
    if not raw:
        return "Intraday"
    val = str(raw).strip()
    if "." in val:
        val = val.rsplit(".", maxsplit=1)[-1]
    low = val.lower()
    if low in ("intraday", "rth", "regular"):
        return "Intraday"
    if low in ("pre", "pre_market", "premarket"):
        return "Pre"
    if low in ("post", "post_market", "postmarket", "after_hours", "afterhours"):
        return "Post"
    if low in ("overnight", "night"):
        return "Overnight"
    return val or "Intraday"


def classify_us_session(ts_utc: datetime) -> str:
    """Classify a UTC timestamp into US 23/5 trading sessions (America/New_York).

    Schedule (ET):
      - Overnight:   21:00–04:00 (Sun–Thu evenings into Mon–Fri early mornings)
      - Pre:         04:00–09:30 (Mon–Fri)
      - Intraday:    09:30–16:00 (Mon–Fri, official primary exchange RTH)
      - Post:        16:00–20:00 (Mon–Fri)
      - Maintenance: 20:00–21:00 (Mon–Thu daily 1h break) or weekend (Fri 20:00–Sun 21:00)
    """
    utc_dt = ts_utc.replace(tzinfo=timezone.utc) if ts_utc.tzinfo is None else ts_utc.astimezone(timezone.utc)
    local_dt = utc_dt.astimezone(MARKET_TIMEZONES[Market.US])
    wd = local_dt.weekday()  # Mon=0 .. Sun=6
    hm = local_dt.hour * 60 + local_dt.minute

    # Weekend closure: Fri >= 20:00, all Saturday, Sun < 21:00
    if wd == 5 or (wd == 4 and hm >= 20 * 60) or (wd == 6 and hm < 21 * 60):
        return "Maintenance"
    # Daily 1h maintenance break: Mon–Thu 20:00–21:00 ET
    if 20 * 60 <= hm < 21 * 60:
        return "Maintenance"
    if hm >= 21 * 60 or hm < 4 * 60:
        return "Overnight"
    if hm < 9 * 60 + 30:
        return "Pre"
    if hm < 16 * 60:
        return "Intraday"
    return "Post"


def is_us_maintenance_window(ts_utc: datetime) -> bool:
    """Return True during the US 23/5 daily 20:00–21:00 ET break or weekend closure."""
    return classify_us_session(ts_utc) == "Maintenance"


def resolve_trading_date(
    ts_utc: datetime,
    market: Market,
    bar_session: str | None = None,
) -> date:
    """Resolve exchange trading date for a bar/event timestamp.

    Under US 23/5 trading, overnight executions between 21:00–23:59 ET (and legacy
    20:00–23:59 ET ATS overnight bars tagged `Overnight`) belong to the NEXT trading date
    (e.g., Sunday 21:00 ET counts toward Monday's trade date).
    """
    utc_dt = ts_utc.replace(tzinfo=timezone.utc) if ts_utc.tzinfo is None else ts_utc.astimezone(timezone.utc)
    local_dt = utc_dt.astimezone(MARKET_TIMEZONES[market])
    d = local_dt.date()
    if market == Market.US:
        norm_sess = normalize_bar_session(bar_session) if bar_session else None
        if local_dt.hour >= 21 or (norm_sess == "Overnight" and local_dt.hour >= 20):
            next_d = d + timedelta(days=1)
            # Guard against synthetic Fri/Sat evening timestamps rolling onto a weekend
            while next_d.weekday() >= 5:
                next_d += timedelta(days=1)
            return next_d
    return d


def resolve_trading_date_str(
    ts_utc: datetime,
    market: Market,
    bar_session: str | None = None,
) -> str:
    return resolve_trading_date(ts_utc, market, bar_session).isoformat()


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
        self.session = normalize_bar_session(self.session)

    @property
    def trading_date(self) -> date:
        return resolve_trading_date(self.timestamp, self.market, self.session)

    @property
    def trading_date_str(self) -> str:
        return self.trading_date.isoformat()

    @property
    def is_rth(self) -> bool:
        return self.session == "Intraday"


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
