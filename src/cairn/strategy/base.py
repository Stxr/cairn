"""Strategy abstractions, technical indicators, and strategy registry."""

from __future__ import annotations

import math
import uuid
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Protocol

from cairn.core.models import Bar, Position, Signal, SignalSide, normalize_bar_session


@dataclass(frozen=True)
class AiDecision:
    """Structured decision returned by an external AI evaluator (e.g. Gemini)."""

    action: str  # "BUY" | "SELL" | "HOLD"
    confidence: float  # 0.0 ~ 1.0
    sentiment: float = 0.0  # -1.0 ~ 1.0
    reason: str = ""
    from_cache: bool = False


class AiEvaluator(Protocol):
    """Protocol decoupling pure strategy code from network LLM providers."""

    def evaluate_bar(
        self,
        *,
        symbol: str,
        bar: Bar,
        recent_bars: list[Bar],
        indicators: dict[str, float],
        position_qty: int,
        news_headlines: list[dict[str, Any]],
    ) -> AiDecision: ...


@dataclass(frozen=True)
class StrategyParamSpec:
    """Declarative parameter metadata exposed to CLI, Web UI, and grid search."""

    name: str
    label: str
    param_type: str  # "int" | "float"
    default: int | float
    min_value: float
    max_value: float
    step: float
    description: str = ""


class StrategyContext:
    """Shared context exposed identically in backtesting and live monitoring."""

    def __init__(self, max_history: int = 500, record_indicators: bool = False) -> None:
        self.max_history = max_history
        self.record_indicators = record_indicators
        self._bars: dict[str, deque[Bar]] = {}
        self.positions: dict[str, Position] = {}
        self.state: dict[str, Any] = {}
        self._indicator_series: dict[str, list[tuple[datetime, float]]] = {}
        self._stop_losses: dict[str, tuple[float, str]] = {}
        self._last_stop_bar_ts: dict[str, datetime] = {}

    def set_stop_loss(self, symbol: str, price: float, reason: str = "盘中移动止损触发") -> None:
        """Arm or update a resting protective stop-loss price evaluated on subsequent bars."""
        sym = symbol.upper()
        if math.isfinite(price) and price > 0.0:
            self._stop_losses[sym] = (float(price), reason)
        else:
            self._stop_losses.pop(sym, None)

    def clear_stop_loss(self, symbol: str) -> None:
        self._stop_losses.pop(symbol.upper(), None)

    def get_stop_loss(self, symbol: str) -> tuple[float, str] | None:
        return self._stop_losses.get(symbol.upper())

    def mark_stop_triggered(self, symbol: str, timestamp: datetime) -> None:
        self._last_stop_bar_ts[symbol.upper()] = timestamp

    def was_stopped_on_bar(self, symbol: str, timestamp: datetime) -> bool:
        return self._last_stop_bar_ts.get(symbol.upper()) == timestamp

    def record_indicator_snapshot(self, timestamp: datetime, values: dict[str, float | int]) -> None:
        """Record per-bar indicator values when enabled (zero overhead in live / grid runs)."""
        if not self.record_indicators:
            return
        for key, val in values.items():
            if isinstance(val, (int, float)) and math.isfinite(val):
                self._indicator_series.setdefault(key, []).append((timestamp, float(val)))

    def get_indicator_series(self) -> dict[str, list[tuple[datetime, float]]]:
        return self._indicator_series

    def push_bar(self, bar: Bar) -> None:
        sym = bar.symbol.upper()
        buf = self._bars.get(sym)
        if buf is None:
            buf = deque(maxlen=self.max_history)
            self._bars[sym] = buf
        # Avoid duplicate timestamp append (update in place if same timestamp)
        if buf and buf[-1].timestamp == bar.timestamp:
            buf[-1] = bar
        else:
            buf.append(bar)

    def history(self, symbol: str, count: int | None = None) -> list[Bar]:
        buf = self._bars.get(symbol.upper())
        if not buf:
            return []
        if count is None or count >= len(buf):
            return list(buf)
        return list(buf)[-count:]

    def closes(self, symbol: str, count: int | None = None) -> list[float]:
        return [b.close for b in self.history(symbol, count)]

    def volumes(self, symbol: str, count: int | None = None) -> list[int]:
        return [b.volume for b in self.history(symbol, count)]

    def position_qty(self, symbol: str) -> int:
        pos = self.positions.get(symbol.upper())
        return pos.quantity if pos else 0

    def available_qty(self, symbol: str) -> int:
        pos = self.positions.get(symbol.upper())
        return pos.available_quantity if pos else 0


# --- Pure-Python numeric helpers (fast, deterministic, zero extra deps) ---


def calc_sma(values: list[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def calc_ema_series(values: list[float], period: int) -> list[float]:
    if period <= 0 or not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def calc_rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = values[i] - values[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(values)):
        delta = values[i] - values[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_bollinger(values: list[float], period: int = 20, num_std: float = 2.0) -> tuple[float, float, float] | None:
    if len(values) < period:
        return None
    window = values[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    std = math.sqrt(var)
    return (mid - num_std * std, mid, mid + num_std * std)


def calc_rvol(volumes: list[int], period: int = 20) -> float:
    """Relative volume: current bar volume divided by trailing SMA volume."""
    if not volumes:
        return 1.0
    win = [float(v) for v in volumes[-period:]]
    avg = sum(win) / len(win) if win else 0.0
    if avg <= 0.0:
        return 1.0
    return volumes[-1] / avg


def calc_obv_series(bars: list[Bar]) -> list[float]:
    """On-Balance Volume (OBV) cumulative series."""
    if not bars:
        return []
    out: list[float] = [0.0]
    for i in range(1, len(bars)):
        prev_c = bars[i - 1].close
        curr_c = bars[i].close
        vol = float(bars[i].volume)
        if curr_c > prev_c:
            out.append(out[-1] + vol)
        elif curr_c < prev_c:
            out.append(out[-1] - vol)
        else:
            out.append(out[-1])
    return out


def calc_cmf(bars: list[Bar], period: int = 20) -> float | None:
    """Chaikin Money Flow (CMF) in [-1, 1] measuring volume-weighted close position."""
    if period <= 0 or len(bars) < period:
        return None
    window = bars[-period:]
    mfv_sum = 0.0
    vol_sum = 0.0
    for b in window:
        hl = b.high - b.low
        mfm = ((b.close - b.low) - (b.high - b.close)) / hl if hl > 1e-12 else 0.0
        vol = float(max(b.volume, 0))
        mfv_sum += mfm * vol
        vol_sum += vol
    if vol_sum <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, mfv_sum / vol_sum))


def calc_mfi(bars: list[Bar], period: int = 14) -> float | None:
    """Money Flow Index (volume-weighted RSI) in [0, 100]."""
    if period <= 0 or len(bars) < period + 1:
        return None
    window = bars[-(period + 1) :]
    pos_mf = 0.0
    neg_mf = 0.0
    for i in range(1, len(window)):
        prev_tp = (window[i - 1].high + window[i - 1].low + window[i - 1].close) / 3.0
        curr_tp = (window[i].high + window[i].low + window[i].close) / 3.0
        raw_mf = curr_tp * float(max(window[i].volume, 0))
        if curr_tp > prev_tp:
            pos_mf += raw_mf
        elif curr_tp < prev_tp:
            neg_mf += raw_mf
    if neg_mf <= 1e-12:
        return 100.0 if pos_mf > 0.0 else 50.0
    ratio = pos_mf / neg_mf
    return 100.0 - (100.0 / (1.0 + ratio))


def calc_atr(bars: list[Bar], period: int = 14) -> float | None:
    """Average True Range (ATR) over trailing window."""
    if period <= 0 or len(bars) < period + 1:
        return None
    window = bars[-(period + 1) :]
    trs: list[float] = []
    for i in range(1, len(window)):
        cur = window[i]
        prev_c = window[i - 1].close
        tr = max(cur.high - cur.low, abs(cur.high - prev_c), abs(cur.low - prev_c))
        trs.append(tr)
    return sum(trs) / len(trs)


@dataclass
class BaseStrategy(ABC):
    name: str
    params: dict[str, Any] = field(default_factory=dict)

    DISPLAY_NAME: ClassVar[str] = ""
    DESCRIPTION: ClassVar[str] = ""
    CATEGORY: ClassVar[str] = "classic"  # "macro" | "volume_price" | "ai" | "classic"
    SUPPORTS_GRID: ClassVar[bool] = True
    DYNAMIC_PORTFOLIO_ALLOCATION: ClassVar[bool] = False
    # Optional session restriction for intraday bars (e.g. frozenset({"Intraday"})).
    # None means the strategy accepts all sessions delivered by the bar stream unless overridden via params.
    ALLOWED_SESSIONS: ClassVar[frozenset[str] | None] = None
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = []

    def accepts_bar_session(self, bar: Bar) -> bool:
        """Return True if this strategy should evaluate `bar` given its trading session."""
        if not bar.period.is_intraday:
            return True
        override = self.params.get("allowed_sessions")
        allowed: frozenset[str] | None = self.ALLOWED_SESSIONS
        if isinstance(override, str):
            low = override.strip().lower()
            if low == "all":
                allowed = None
            elif low in ("intraday", "rth", "rth_only"):
                allowed = frozenset({"Intraday"})
            elif low:
                allowed = frozenset(normalize_bar_session(p) for p in override.split(",") if p.strip())
        elif isinstance(override, (list, tuple, set, frozenset)):
            allowed = frozenset(normalize_bar_session(str(p)) for p in override if str(p).strip())
        if allowed is None:
            return True
        return normalize_bar_session(bar.session) in allowed

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        return {spec.name: spec.default for spec in cls.PARAM_SPECS}

    @classmethod
    def validate_params(cls, params: dict[str, Any]) -> bool:
        """Return False to skip semantically invalid parameter combinations in grid search."""
        return True

    @classmethod
    def indicator_pane(cls, indicator_name: str) -> str:
        """Classify an indicator series as 'main' (price overlay) or 'sub' (separate pane)."""
        lower = indicator_name.lower()
        if lower.startswith(("ema_", "sma_", "bb_", "orb_", "vwap", "dc_", "stop_")):
            return "main"
        return "sub"

    def on_init(self, ctx: StrategyContext) -> None:
        pass

    @abstractmethod
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        """Process a newly closed bar and optionally return BUY/SELL signals."""

    def make_signal(
        self,
        bar: Bar,
        side: SignalSide,
        reason: str,
        indicators: dict[str, float | str] | None = None,
        strength: float = 1.0,
        target_weight: float | None = None,
    ) -> Signal:
        return Signal(
            signal_id=f"{self.name}:{bar.symbol}:{bar.timestamp.isoformat()}:{side.value}:{uuid.uuid4().hex[:6]}",
            strategy=self.name,
            strategy_display_name=self.DISPLAY_NAME or self.name,
            symbol=bar.symbol.upper(),
            market=bar.market,
            period=bar.period,
            side=side,
            price=bar.close,
            timestamp=bar.timestamp,
            reason=reason,
            strength=strength,
            indicators=indicators or {},
            target_weight=target_weight,
        )
