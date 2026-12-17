"""Pydantic request and response schemas for the Cairn Web API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from cairn.core.models import AdjustMode, Period, TradeSessionFilter
from cairn.service.data_sync_service import DataSource


class BacktestRunRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    period: Period = Period.MIN_1
    strategy_type: str = "ema_cross"
    params: dict[str, Any] = Field(default_factory=dict)
    start: str | None = Field(default=None, description="ISO 日期 YYYY-MM-DD")
    end: str | None = Field(default=None, description="ISO 日期 YYYY-MM-DD")
    days: int | None = Field(default=None, ge=1, le=3650, description="未传 start 时向前回溯天数；留空表示使用全部本地缓存")
    capital: float = Field(default=100_000.0, gt=0)
    position_pct: float = Field(default=0.995, ge=0.1, le=1.0, description="可用资金仓位上限（0.1~1.0，默认 0.995 即 99.5%）")
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    cash_yield_annual: float = Field(default=0.0, ge=0.0, le=0.2, description="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）")
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
    include_indicators: bool = True
    auto_sync: bool = Field(default=True, description="本地缓存缺失时自动通过 Longbridge HTTP 增量拉取")
    refresh_latest: bool = Field(default=False, description="先增量追尾同步本地最新 K 线再回测")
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
    position_pct: float = Field(default=0.995, ge=0.1, le=1.0, description="可用资金仓位上限（0.1~1.0，默认 0.995 即 99.5%）")
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    cash_yield_annual: float = Field(default=0.0, ge=0.0, le=0.2, description="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）")
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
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
    position_pct: float = Field(default=0.995, ge=0.1, le=1.0, description="可用资金仓位上限（0.1~1.0，默认 0.995 即 99.5%）")
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    cash_yield_annual: float = Field(default=0.0, ge=0.0, le=0.2, description="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）")
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
    auto_sync: bool = True
    refresh_latest: bool = False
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
    position_pct: float = Field(default=0.995, ge=0.1, le=1.0, description="可用资金仓位上限（0.1~1.0，默认 0.995 即 99.5%）")
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    cash_yield_annual: float = Field(default=0.0, ge=0.0, le=0.2, description="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）")
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
    auto_sync: bool = True
    refresh_latest: bool = False


class PortfolioAllocationItem(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 510300.SH / 159915.SZ / 588000.SH")
    weight: float = Field(..., gt=0.0, le=100.0, description="配置权重（系统自动归一化）")


class PortfolioBacktestRequest(BaseModel):
    allocations: list[PortfolioAllocationItem] = Field(..., min_length=1, max_length=12)
    period: Period = Period.DAY
    strategy_type: str = "etf_flow_regime"
    params: dict[str, Any] = Field(default_factory=dict)
    rebalance_days: int = Field(default=60, ge=0, le=365, description="周期再平衡间隔交易日数（0 表示仅信号驱动）")
    rebalance_drift_threshold: float = Field(default=0.02, ge=0.0, le=0.5, description="周期再平衡偏离阈值（如 0.02 表示仓位偏离 ≥ 2% 时才调仓）")
    cash_yield_annual: float = Field(default=0.0, ge=0.0, le=0.2, description="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）")
    start: str | None = None
    end: str | None = None
    days: int | None = Field(default=None, ge=1, le=5500, description="未传 start 时向前回溯天数；留空表示全部共同历史")
    capital: float = Field(default=100_000.0, gt=0)
    position_pct: float = Field(default=0.995, ge=0.1, le=1.0, description="可用资金仓位上限（0.1~1.0，默认 0.995 即 99.5%）")
    slippage_bps: float = Field(default=2.0, ge=0.0, le=500.0)
    adjust: AdjustMode = AdjustMode.FORWARD
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    include_bars: bool = True
    auto_sync: bool = True


class SyncRequest(BaseModel):
    symbols: list[str] | None = Field(default=None, description="留空则同步 config/universe.yaml 全部观察标的")
    period: Period = Period.MIN_1
    days: int = Field(default=15, ge=1, le=3650)
    start: str | None = None
    end: str | None = None
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    force_refresh: bool = False
    source: DataSource = Field(
        default=DataSource.AUTO,
        description="数据源路由: auto（默认智能路由）| longbridge | tushare",
    )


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
    channels: list[str] | None = Field(default=None, description="可选限定测试渠道列表，如 ['feishu', 'weixin']")
    feishu_target: str | None = Field(default=None, description="可选限定单个飞书接收目标（chat_id / open_id），仅向该目标发测试卡")


class AiAnalyzeRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    period: Period = Period.MIN_5
    days: int = Field(default=7, ge=1, le=365)
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    adjust: AdjustMode = AdjustMode.FORWARD
    auto_sync: bool = True
    run_backtest: bool = Field(default=True, description="自动对全部内置确定性策略执行本地回测验证并注入研判上下文")
    model: str | None = Field(default=None, description="可选覆盖默认 AI 模型")
    thinking_level: str | None = Field(default=None, description="可选覆盖推理思考档位: low | medium | high | off")
    force_refresh_news: bool = False


class AiConfigUpdateRequest(BaseModel):
    provider: str | None = Field(default=None, description="AI Provider，如 gemini")
    model: str | None = Field(default=None, description="默认模型 ID，如 gemini-4-neon")
    thinking_level: str | None = Field(default=None, description="推理思考档位: low | medium | high | off")


class CatalogSyncRequest(BaseModel):
    markets: list[str] = Field(default_factory=lambda: ["CN", "HK", "US"])


class TushareConfigUpdateRequest(BaseModel):
    enabled: bool = Field(..., description="是否启用 Tushare 数据源（关闭后自动回退 Longbridge + 动态前复权）")


class Jin10ConfigUpdateRequest(BaseModel):
    enabled: bool | None = Field(default=None, description="是否启用金十数据 MCP 服务")
    token: str | None = Field(default=None, description="Bearer Token（留空保持不变，绝不回传明文）")
    server_url: str | None = Field(default=None, description="MCP Server URL（默认 https://mcp.jin10.com/mcp）")
    daily_budget: int | None = Field(default=None, ge=10, le=1500, description="单工具每日本地安全配额上限（官方上限 1500）")


class WeixinQrStartRequest(BaseModel):
    force: bool = Field(default=False, description="是否强制刷新二维码")


class WeixinVerifyCodeRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32, description="手机微信显示的数字配对码")


class MacroSignalRunRequest(BaseModel):
    symbols: list[str] | None = Field(default=None, description="可选覆盖监听标的列表，留空沿用配置")
    sync_data: bool = Field(default=True, description="扫描前先增量同步目标标的日线")
    refresh_macro: bool = Field(default=True, description="扫描前从免费公开源增量刷新中国宏观指标")
    notify: bool = Field(default=True, description="触发新信号时推送到飞书/微信/macOS")
    force_notify: bool = Field(default=False, description="今日无新变动时也强制推送当前状态快照用于联调")


class MacroSignalConfigRequest(BaseModel):
    symbols: list[str] | None = Field(default=None, description="监听标的列表，例如 ['159915.SZ']")
    buy_only: bool | None = Field(default=None, description="是否仅推送买入/加仓信号")


class MacroSignalScheduleRequest(BaseModel):
    enabled: bool = Field(..., description="是否开启工作日盘后自动扫描（macOS launchd）")
    hour: int = Field(default=15, ge=0, le=23)
    minute: int = Field(default=35, ge=0, le=59)


class ChannelToggleRequest(BaseModel):
    enabled: bool = Field(..., description="是否启用该通知渠道")


class FeishuChannelConfigRequest(BaseModel):
    app_id: str | None = Field(default=None, description="飞书自建应用 App ID")
    app_secret: str | None = Field(default=None, description="飞书自建应用 App Secret（留空保持不变）")
    receive_id: str | None = Field(default=None, description="默认推送目标 open_id 或 chat_id（支持逗号分隔多目标）")
    domain: str | None = Field(default=None, description="feishu | lark")


class FeishuTargetUpsertRequest(BaseModel):
    receive_id: str = Field(..., min_length=1, description="飞书接收目标 chat_id (oc_xxx) 或 open_id (ou_xxx)")
    name: str = Field(default="", max_length=120, description="目标显示名称（如群名/私聊备注）")
    receive_id_type: str = Field(default="auto", description="auto | chat_id | open_id | union_id | user_id")
    enabled: bool = Field(default=True, description="是否启用向该目标推送")
    strategies: list[str] = Field(default_factory=list, description="订阅的监控策略实例名称列表（receive_all=false 时生效）")
    receive_all: bool = Field(default=False, description="是否接收全部策略信号")
    receive_ops_alerts: bool = Field(default=False, description="是否接收系统运维告警与备份通知")


class MonitorStrategyUpsertRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80, description="策略实例唯一名称，如 macro_all_weather_cyb")
    type: str = Field(..., min_length=1, description="策略类型 key，如 macro_all_weather / ema_cross")
    enabled: bool = Field(default=True)
    period: str = Field(default="1m", description="监控周期: 1m | 5m | 15m | 1h | day")
    symbols: list[str] = Field(..., min_length=1, description="监听标的列表")
    params: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=list, description="推送渠道白名单（留空跟随全局已启用渠道）")
    buy_only: bool = Field(default=False, description="仅推送买入/加仓信号")
    feishu_targets: list[str] | None = Field(
        default=None,
        description="可选同步定向飞书群组/目标订阅列表（仅更新非 receive_all 的定向目标）",
    )


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(..., min_length=3, description="如 700.HK / AAPL.US / 600519.SH")
    name: str = Field(default="", description="可选显示名称；留空自动从本地目录/元数据补全")
    session: TradeSessionFilter | None = Field(default=None, description="可选交易时段覆写: intraday | all")


class WatchlistBatchItem(BaseModel):
    symbol: str = Field(..., min_length=1, description="如 700.HK / AAPL.US / 600519.SH")
    name: str = Field(default="", description="可选显示名称")


class WatchlistBatchAddRequest(BaseModel):
    items: list[WatchlistBatchItem] = Field(..., min_length=1, max_length=200)
    session: TradeSessionFilter | None = Field(default=None, description="可选交易时段覆写: intraday | all")


class WatchlistBatchRemoveRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=1, max_length=500)


class BackupRunRequest(BaseModel):
    remote: str | None = Field(default=None, description="可选覆盖 rclone 目标路径，如 gdrive:cairn-backup")
    data_only: bool = Field(default=False, description="仅备份 ~/.cairn/data（不含 config 和 reports）")
    mirror: bool = Field(default=False, description="使用 rclone sync 镜像删除远端多余文件（默认 copy 安全增量）")
    dry_run: bool = Field(default=False, description="仅预演变更，不实际上传")
    background: bool = Field(default=True, description="后台异步执行，立即返回（推荐 Web 端保持 true）")


class BackupScheduleRequest(BaseModel):
    enabled: bool = Field(..., description="是否开启自动定时增量同步")
    interval_hours: int = Field(default=6, description="定时间隔小时数（支持 1 / 2 / 4 / 6 / 12 / 24）")
    remote: str | None = Field(default=None, description="可选覆盖目标路径")
    data_only: bool = Field(default=False, description="定时任务是否仅备份 data/")


class GlobalFavoritesUpdateRequest(BaseModel):
    items: list[str] = Field(default_factory=list, max_length=200)


class OpsRepairGapsRequest(BaseModel):
    lookback_days: int = Field(default=14, ge=1, le=90)
    market: str | None = Field(default=None, description="可选市场过滤: CN | HK | US")
    max_retries: int = Field(default=15, ge=0, le=30)
    background: bool = Field(default=True, description="后台异步执行，立即返回")


class OpsSyncDailyRequest(BaseModel):
    markets: list[str] | None = Field(default=None, description="可选市场列表，如 ['CN', 'HK'] 或 ['US']")
    max_retries: int = Field(default=15, ge=0, le=30)
    background: bool = Field(default=True, description="后台异步执行，立即返回")


class OpsScheduleRequest(BaseModel):
    enabled: bool = Field(..., description="true=安装/刷新定时任务，false=卸载")
    apac: str = Field(default="16:45", description="亚太 (CN/HK) 盘后增量时间 HH:MM")
    us: str = Field(default="06:45", description="美股 (US) 增量时间 HH:MM（常规盘 06:45；若含 23h 全时段标的建议设维护窗 09:15/夏令时 08:15）")
    gap_check: str = Field(default="07:30", description="每日 1m 缺口巡检补全时间 HH:MM（含美股全时段建议 09:30）")
    max_retries: int = Field(default=15, ge=0, le=30)
