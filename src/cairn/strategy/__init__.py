"""Built-in strategy implementations and registry."""

from __future__ import annotations

from typing import Any

from cairn.strategy.base import BaseStrategy
from cairn.strategy.builtins.ai_fusion import AiFusionStrategy
from cairn.strategy.builtins.cross_asset_rotation import CrossAssetEtfRotationStrategy
from cairn.strategy.builtins.ema_cross import EmaCrossStrategy
from cairn.strategy.builtins.etf_flow_regime import EtfFlowRegimeStrategy
from cairn.strategy.builtins.fast_trend_guard import FastTrendGuardStrategy
from cairn.strategy.builtins.gold_macro_all_weather import GoldMacroAllWeatherStrategy
from cairn.strategy.builtins.macro_all_weather import MacroAllWeatherStrategy
from cairn.strategy.builtins.mfi_flow import MfiFlowStrategy
from cairn.strategy.builtins.open_momentum_intraday import OpenMomentumIntradayStrategy
from cairn.strategy.builtins.orb_breakout import OrbBreakoutStrategy
from cairn.strategy.builtins.overnight_intraday_div import OvernightIntradayDivStrategy
from cairn.strategy.builtins.rsi_reversion import RsiReversionStrategy
from cairn.strategy.builtins.trend_pullback_swing import TrendPullbackSwingStrategy
from cairn.strategy.builtins.us_macro_all_weather import UsMacroAllWeatherStrategy
from cairn.strategy.builtins.vpa_breakout import VpaBreakoutStrategy
from cairn.strategy.builtins.vwap_reversion import VwapReversionStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    # Macro Flow & Economic Cycle (宏观资金流与经济周期)
    "macro_all_weather": MacroAllWeatherStrategy,
    "us_macro_all_weather": UsMacroAllWeatherStrategy,
    "gold_macro_all_weather": GoldMacroAllWeatherStrategy,
    "cross_asset_rotation": CrossAssetEtfRotationStrategy,
    "etf_flow_regime": EtfFlowRegimeStrategy,
    # Volume-Price & Short-Term Microstructure (量价结合与短线因子)
    "overnight_intraday_div": OvernightIntradayDivStrategy,
    "trend_pullback_swing": TrendPullbackSwingStrategy,
    "fast_trend_guard": FastTrendGuardStrategy,
    "open_momentum_intraday": OpenMomentumIntradayStrategy,
    "vwap_reversion": VwapReversionStrategy,
    "vpa_breakout": VpaBreakoutStrategy,
    "mfi_flow": MfiFlowStrategy,
    # AI Hybrid (Pluggable LLM Provider)
    "ai_fusion": AiFusionStrategy,
    # Classic Technicals
    "ema_cross": EmaCrossStrategy,
    "rsi_reversion": RsiReversionStrategy,
    "orb_breakout": OrbBreakoutStrategy,
}

# Preserve meaningful display order: macro -> volume_price -> ai -> classic
_DISPLAY_ORDER = [
    "macro_all_weather",
    "us_macro_all_weather",
    "gold_macro_all_weather",
    "cross_asset_rotation",
    "etf_flow_regime",
    "overnight_intraday_div",
    "trend_pullback_swing",
    "fast_trend_guard",
    "open_momentum_intraday",
    "vwap_reversion",
    "vpa_breakout",
    "mfi_flow",
    "ai_fusion",
    "ema_cross",
    "orb_breakout",
    "rsi_reversion",
]


def create_strategy(strategy_type: str, name: str | None = None, params: dict[str, Any] | None = None) -> BaseStrategy:
    key = strategy_type.lower().strip()
    if key not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy type '{strategy_type}'. Available: {sorted(STRATEGY_REGISTRY)}")
    cls = STRATEGY_REGISTRY[key]
    return cls(name=name or key, params=params or {})


def get_strategy_display_name(strategy_type: str) -> str:
    """Return canonical Chinese display name from `STRATEGY_REGISTRY` (single source of truth)."""
    key = strategy_type.lower().strip()
    cls = STRATEGY_REGISTRY.get(key)
    return (cls.DISPLAY_NAME or key) if cls is not None else strategy_type


def list_strategy_metadata() -> list[dict[str, Any]]:
    """Return declarative metadata & parameter schemas for all registered strategies."""
    ordered_keys = [k for k in _DISPLAY_ORDER if k in STRATEGY_REGISTRY]
    for k in sorted(STRATEGY_REGISTRY):
        if k not in ordered_keys:
            ordered_keys.append(k)

    items: list[dict[str, Any]] = []
    for key in ordered_keys:
        cls = STRATEGY_REGISTRY[key]
        items.append(
            {
                "type": key,
                "display_name": cls.DISPLAY_NAME or key,
                "description": cls.DESCRIPTION,
                "category": cls.CATEGORY,
                "supports_grid": cls.SUPPORTS_GRID,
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
