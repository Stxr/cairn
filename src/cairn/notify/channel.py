"""Unified notification channel abstraction: semantic `NotificationMessage` + per-channel `render()` & `deliver()`."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from cairn.core.models import Market, Period, Signal, SignalSide

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class NotificationKind(StrEnum):
    """Semantic category of an outbound notification — strictly separates real trades from tests/snapshots."""

    SIGNAL = "signal"
    SNAPSHOT = "snapshot"
    TEST = "test"
    ALERT = "alert"


SPECIAL_STRATEGY_LABELS: dict[str, str] = {
    "cairn_self_test": "通道联调测试",
}

INDICATOR_LABELS: dict[str, tuple[str, str]] = {
    "score": ("亮灯评分", ""),
    "erp_pct": ("股债性价比 ERP", "%"),
    "ERP_PCT": ("股债性价比 ERP", "%"),
    "m1_accel_3m": ("M1 3个月加速", "%"),
    "M1_ACCEL_3M": ("M1 3个月加速", "%"),
    "credit_impulse": ("社融信用脉冲", "%"),
    "CREDIT_IMPULSE": ("社融信用脉冲", "%"),
    "cpi_ppi_scissors": ("CPI-PPI 剪刀差", "%"),
    "CPI_PPI_SCISSORS": ("CPI-PPI 剪刀差", "%"),
    "tbr_slope": ("短端加息斜率", "%"),
    "TBR_SLOPE": ("短端加息斜率", "%"),
    "y2_minus_dff": ("2Y-联邦基金利差", "%"),
    "Y2_MINUS_DFF": ("2Y-联邦基金利差", "%"),
    "dy2_60d": ("2Y美债60日冲击", "%"),
    "DY2_60D": ("2Y美债60日冲击", "%"),
    "dreal10_60d": ("10Y TIPS实际利率冲击", "%"),
    "DREAL10_60D": ("10Y TIPS实际利率冲击", "%"),
    "dslope_10_2_60d": ("10Y-2Y利差变动", "%"),
    "DSLOPE_10_2_60D": ("10Y-2Y利差变动", "%"),
    "DT5YIFR_60D": ("5Y5Y远期通胀变动", "%"),
    "rv20_pct": ("20日年化波动率", "%"),
    "RV20_PCT": ("20日年化波动率", "%"),
    "decision_score": ("Decision鹰鸽分(0-4)", ""),
    "DECISION_SCORE": ("Decision鹰鸽分(0-4)", ""),
    "decision_tilt_pct": ("Decision仓位修正", "%"),
    "SMA_60": ("60日均线 SMA60", ""),
    "ema_9": ("EMA 9", ""),
    "ema_21": ("EMA 21", ""),
    "vol_ratio": ("量比", "x"),
    # Short-term microstructure / swing strategies
    "open_window_ret_pct": ("开盘窗口涨幅", "%"),
    "day_open": ("今日开盘价", ""),
    "cum_on_id_div_pct": ("累计隔夜-日内背离", "%"),
    "today_on_id_div_pct": ("当日隔夜-日内背离", "%"),
    "today_id_ret_pct": ("当日日内收益", "%"),
    "ibs": ("日内收盘位置 IBS", ""),
    "pb_ret_pct": ("短期回撤", "%"),
    "atr14_pct": ("14日振幅 ATR%", "%"),
    "dist_slow_pct": ("相对慢线乖离", "%"),
    "rv_ann_pct": ("短期年化波动率", "%"),
    "stop_price": ("建议盘中止损价", ""),
}


def strategy_display_name(strategy: str | Signal) -> str:
    """Resolve canonical Chinese display name from Signal metadata or `STRATEGY_REGISTRY` (single source of truth)."""
    if isinstance(strategy, Signal):
        explicit = strategy.strategy_display_name.strip()
        if explicit and explicit != strategy.strategy:
            return explicit
        raw = explicit or strategy.strategy
    else:
        raw = str(strategy)

    key = raw.strip()
    if not key:
        return ""
    low = key.lower()
    if low in SPECIAL_STRATEGY_LABELS:
        return SPECIAL_STRATEGY_LABELS[low]

    from cairn.strategy import get_strategy_display_name

    resolved = get_strategy_display_name(low)
    return resolved if resolved != low else key


def indicator_display(key: str, val: Any) -> tuple[str, str]:
    label, suffix = INDICATOR_LABELS.get(key, (key, ""))
    if isinstance(val, (int, float)):
        return label, f"{val}{suffix}"
    return label, str(val)


def format_weight_bar(weight_pct: float) -> str:
    """Render a compact 5-slot visual bar for 0~100% target weight."""
    clamped = max(0.0, min(100.0, float(weight_pct)))
    filled = int(round(clamped / 20.0))
    return "🟩" * filled + "⬜" * (5 - filled)


@dataclass
class NotificationMessage:
    """Channel-agnostic notification payload rendered independently by each Channel."""

    kind: NotificationKind
    title: str
    summary: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    signal: Signal | None = None
    symbol_name: str = ""
    strategy_name: str = ""
    fields: list[tuple[str, str]] = field(default_factory=list)
    indicators: dict[str, float | str] = field(default_factory=dict)
    severity: str = "info"  # info | warning | error
    target_channels: list[str] | None = None  # optional filter of logical channel keys: feishu | weixin | macos | console
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_signal(
        cls,
        signal: Signal,
        *,
        kind: NotificationKind = NotificationKind.SIGNAL,
        symbol_name: str = "",
        strategy_name: str = "",
        target_channels: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> NotificationMessage:
        sym_label = f"{signal.symbol} {symbol_name.strip()}".strip()
        resolved_strategy = strategy_name.strip() or strategy_display_name(signal)
        if kind == NotificationKind.TEST:
            title = f"通道联调测试 · {sym_label}"
            severity = "info"
        elif kind == NotificationKind.SNAPSHOT:
            title = f"盘后状态快照（无新信号） · {sym_label}"
            severity = "info"
        else:
            side_cn = "买入 / 加仓信号" if signal.side == SignalSide.BUY else "卖出 / 减仓信号"
            title = f"{side_cn} · {sym_label}"
            severity = "info" if signal.side == SignalSide.BUY else "warning"
        return cls(
            kind=kind,
            title=title,
            summary=signal.reason,
            timestamp=signal.timestamp,
            signal=signal,
            symbol_name=symbol_name.strip(),
            strategy_name=resolved_strategy,
            indicators=dict(signal.indicators),
            severity=severity,
            target_channels=target_channels,
            metadata=dict(metadata or {}),
        )

    @classmethod
    def alert(
        cls,
        *,
        title: str,
        summary: str,
        fields: list[tuple[str, str]] | None = None,
        severity: str = "error",
        target_channels: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> NotificationMessage:
        return cls(
            kind=NotificationKind.ALERT,
            title=title,
            summary=summary,
            timestamp=datetime.now(timezone.utc),
            fields=list(fields or []),
            severity=severity,
            target_channels=target_channels,
            metadata=dict(metadata or {}),
        )


class NotificationChannel(ABC):
    """Abstract outbound notification channel separating `render()` from `deliver()`."""

    name: str = "base"
    channel_key: str = "base"  # logical key used by user channel checkboxes: feishu | weixin | macos | console

    def accepts_message(self, message: NotificationMessage) -> bool:
        """Return False to cleanly skip delivery when routing rules exclude this channel."""
        return True

    def render(self, message: NotificationMessage) -> Any:
        """Render a `NotificationMessage` into this channel's native representation."""
        return f"{message.title}\n{message.summary}"

    @abstractmethod
    async def deliver(self, rendered: Any) -> bool:
        """Deliver a channel-native rendered payload. Returns True on success."""

    async def send_message(self, message: NotificationMessage) -> bool:
        rendered = self.render(message)
        return await self.deliver(rendered)

    async def send(self, signal: Signal) -> bool:
        """Backward-compatible helper for dispatching a real trading `Signal`."""
        return await self.send_message(NotificationMessage.from_signal(signal, kind=NotificationKind.SIGNAL))
