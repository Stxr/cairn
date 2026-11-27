"""Strategy abstractions, technical indicators, and strategy registry."""

from __future__ import annotations

import math
import uuid
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

from cairn.core.models import Bar, Position, Signal, SignalSide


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


@dataclass
class BaseStrategy(ABC):
    name: str
    params: dict[str, Any] = field(default_factory=dict)

    DISPLAY_NAME: ClassVar[str] = ""
    DESCRIPTION: ClassVar[str] = ""
    PARAM_SPECS: ClassVar[list[StrategyParamSpec]] = []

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
        if lower.startswith(("ema_", "sma_", "bb_", "orb_")):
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
    ) -> Signal:
        return Signal(
            signal_id=f"{self.name}:{bar.symbol}:{bar.timestamp.isoformat()}:{side.value}:{uuid.uuid4().hex[:6]}",
            strategy=self.name,
            symbol=bar.symbol.upper(),
            market=bar.market,
            period=bar.period,
            side=side,
            price=bar.close,
            timestamp=bar.timestamp,
            reason=reason,
            strength=strength,
            indicators=indicators or {},
        )
