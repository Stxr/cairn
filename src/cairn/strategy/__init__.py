"""Built-in strategy implementations and registry."""

from __future__ import annotations

from typing import Any

from cairn.strategy.base import BaseStrategy
from cairn.strategy.builtins.ema_cross import EmaCrossStrategy
from cairn.strategy.builtins.orb_breakout import OrbBreakoutStrategy
from cairn.strategy.builtins.rsi_reversion import RsiReversionStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    "ema_cross": EmaCrossStrategy,
    "rsi_reversion": RsiReversionStrategy,
    "orb_breakout": OrbBreakoutStrategy,
}


def create_strategy(strategy_type: str, name: str | None = None, params: dict[str, Any] | None = None) -> BaseStrategy:
    key = strategy_type.lower().strip()
    if key not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy type '{strategy_type}'. Available: {sorted(STRATEGY_REGISTRY)}")
    cls = STRATEGY_REGISTRY[key]
    return cls(name=name or key, params=params or {})


def list_strategy_metadata() -> list[dict[str, Any]]:
    """Return declarative metadata & parameter schemas for all registered strategies."""
    items: list[dict[str, Any]] = []
    for key in sorted(STRATEGY_REGISTRY):
        cls = STRATEGY_REGISTRY[key]
        items.append(
            {
                "type": key,
                "display_name": cls.DISPLAY_NAME or key,
                "description": cls.DESCRIPTION,
                "params": [
                    {
                        "name": s.name,
                        "label": s.label,
                        "type": s.param_type,
                        "default": s.default,
                        "min": s.min_value,
                        "max": s.max_value,
                        "step": s.step,
                        "description": s.description,
                    }
                    for s in cls.PARAM_SPECS
                ],
            }
        )
    return items
