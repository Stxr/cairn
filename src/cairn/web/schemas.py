"""Pydantic request and response schemas for the Cairn Web API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from cairn.core.models import AdjustMode, Period, TradeSessionFilter


class BacktestRunRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    period: Period = Period.MIN_1
    strategy_type: str = "ema_cross"
    params: dict[str, Any] = Field(default_factory=dict)
    start: str | None = Field(default=None, description="ISO 日期 YYYY-MM-DD")
    end: str | None = Field(default=None, description="ISO 日期 YYYY-MM-DD")
    days: int | None = Field(default=None, ge=1, le=3650, description="未传 start 时向前回溯天数；留空表示使用全部本地缓存")
    capital: float = Field(default=100_000.0, gt=0)
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
    include_indicators: bool = True
    auto_sync: bool = Field(default=True, description="本地缓存缺失时自动通过 Longbridge HTTP 增量拉取")
    ai_model: str | None = Field(default=None, description="仅 AI 策略生效：可选覆盖默认 AI 模型 ID")
    ai_thinking_level: str | None = Field(default=None, description="仅 AI 策略生效：可选覆盖推理思考档位 (low|medium|high|off)")


class BacktestBatchRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=1, max_length=30)
    period: Period = Period.MIN_1
    strategy_type: str = "ema_cross"
    params: dict[str, Any] = Field(default_factory=dict)
    metric: str = Field(default="sharpe_ratio", description="排序指标")
    start: str | None = None
    end: str | None = None
    days: int | None = Field(default=None, ge=1, le=3650)
    capital: float = Field(default=100_000.0, gt=0)
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    auto_sync: bool = True


class BacktestCompareStrategiesRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    period: Period = Period.MIN_1
    strategy_types: list[str] | None = Field(
        default=None,
        description="待对比策略列表；留空表示对比全部内置确定性策略",
    )
    params_by_strategy: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="可选按策略覆写的参数映射",
    )
    metric: str = Field(default="sharpe_ratio", description="排序指标")
    start: str | None = None
    end: str | None = None
    days: int | None = Field(default=None, ge=1, le=3650)
    capital: float = Field(default=100_000.0, gt=0)
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    auto_sync: bool = True
    ai_model: str | None = None
    ai_thinking_level: str | None = None


class GridSearchRequest(BaseModel):
    symbol: str = Field(..., min_length=3)
    period: Period = Period.MIN_1
    strategy_type: str = "ema_cross"
    base_params: dict[str, Any] = Field(default_factory=dict)
    x_param: str
    x_values: list[int | float] = Field(..., min_length=1, max_length=50)
    y_param: str | None = None
    y_values: list[int | float] | None = None
    metric: str = "sharpe_ratio"
    start: str | None = None
    end: str | None = None
    days: int | None = Field(default=None, ge=1, le=3650)
    capital: float = Field(default=100_000.0, gt=0)
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    auto_sync: bool = True


class SyncRequest(BaseModel):
    symbols: list[str] | None = Field(default=None, description="留空则同步 config/universe.yaml 全部观察标的")
    period: Period = Period.MIN_1
    days: int = Field(default=15, ge=1, le=3650)
    start: str | None = None
    end: str | None = None
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    force_refresh: bool = False


class OAuthStartRequest(BaseModel):
    region: str = Field(default="global", description="注册/接入节点: global | cn | hk")
    client_name: str = Field(default="Cairn Quant", min_length=1, max_length=64)
    force_reauth: bool = False


class TokenConfigRequest(BaseModel):
    app_key: str = Field(..., min_length=1)
    app_secret: str = Field(..., min_length=1)
    access_token: str = Field(..., min_length=1)
    region: str = ""
    enable_overnight: bool = True


class ConnectionPrefsRequest(BaseModel):
    region: str | None = None
    enable_overnight: bool | None = None


class QuotaSeedRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=1, max_length=100)


class MonitorStartRequest(BaseModel):
    start_feishu_ws: bool = True


class NotifyTestRequest(BaseModel):
    symbol: str = Field(default="600519.SH", min_length=3)


class AiAnalyzeRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    period: Period = Period.MIN_5
    days: int = Field(default=7, ge=1, le=365)
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    adjust: AdjustMode = AdjustMode.FORWARD
    auto_sync: bool = True
    model: str | None = Field(default=None, description="可选覆盖默认 AI 模型")
    thinking_level: str | None = Field(default=None, description="可选覆盖推理思考档位: low | medium | high | off")
    force_refresh_news: bool = False


class AiConfigUpdateRequest(BaseModel):
    provider: str | None = Field(default=None, description="AI Provider，如 gemini")
    model: str | None = Field(default=None, description="默认模型 ID，如 gemini-4-neon")
    thinking_level: str | None = Field(default=None, description="推理思考档位: low | medium | high | off")


class CatalogSyncRequest(BaseModel):
    markets: list[str] = Field(default_factory=lambda: ["CN", "HK", "US"])


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    name: str = Field(default="", description="可选显示名称；留空自动从本地目录/元数据补全")
    session: TradeSessionFilter | None = Field(default=None, description="可选交易时段覆写: intraday | all")
