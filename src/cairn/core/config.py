"""Configuration loading from .env and YAML files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from cairn.core.models import ExecutionMode, Market, Period, TradeSessionFilter


class CairnSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Auth
    cairn_auth_mode: str = Field(default="oauth", alias="CAIRN_AUTH_MODE")
    cairn_oauth_client_id: str = Field(default="", alias="CAIRN_OAUTH_CLIENT_ID")
    longbridge_app_key: str = Field(default="", alias="LONGBRIDGE_APP_KEY")
    longbridge_app_secret: str = Field(default="", alias="LONGBRIDGE_APP_SECRET")
    longbridge_access_token: str = Field(default="", alias="LONGBRIDGE_ACCESS_TOKEN")
    longbridge_region: str = Field(default="", alias="LONGBRIDGE_REGION")
    longbridge_enable_overnight: bool = Field(default=True, alias="LONGBRIDGE_ENABLE_OVERNIGHT")

    # Execution & safety
    cairn_execution_mode: ExecutionMode = Field(
        default=ExecutionMode.SIGNAL_ONLY,
        alias="CAIRN_EXECUTION_MODE",
    )
    cairn_confirm_member_id: str = Field(default="", alias="CAIRN_CONFIRM_MEMBER_ID")

    # Free quota guard
    cairn_monthly_quota_budget: int = Field(default=380, alias="CAIRN_MONTHLY_QUOTA_BUDGET")

    # Notifications
    cairn_notify_console: bool = Field(default=True, alias="CAIRN_NOTIFY_CONSOLE")
    cairn_notify_macos: bool = Field(default=True, alias="CAIRN_NOTIFY_MACOS")
    # Feishu Self-Built App (OpenAPI outbound + WebSocket inbound — recommended)
    cairn_feishu_app_id: str = Field(default="", alias="CAIRN_FEISHU_APP_ID")
    cairn_feishu_app_secret: str = Field(default="", alias="CAIRN_FEISHU_APP_SECRET")
    cairn_feishu_receive_id: str = Field(default="", alias="CAIRN_FEISHU_RECEIVE_ID")
    cairn_feishu_receive_id_type: str = Field(default="auto", alias="CAIRN_FEISHU_RECEIVE_ID_TYPE")
    cairn_feishu_domain: str = Field(default="feishu", alias="CAIRN_FEISHU_DOMAIN")
    cairn_feishu_ws_enabled: bool = Field(default=True, alias="CAIRN_FEISHU_WS_ENABLED")
    cairn_feishu_allowed_open_ids: str = Field(default="", alias="CAIRN_FEISHU_ALLOWED_OPEN_IDS")
    # Optional legacy custom group webhook fallback
    cairn_feishu_webhook_url: str = Field(default="", alias="CAIRN_FEISHU_WEBHOOK_URL")
    cairn_feishu_secret: str = Field(default="", alias="CAIRN_FEISHU_SECRET")
    cairn_signal_cooldown_seconds: int = Field(default=300, alias="CAIRN_SIGNAL_COOLDOWN_SECONDS")

    # Paths
    cairn_data_dir: Path = Field(default=Path("data"), alias="CAIRN_DATA_DIR")
    cairn_reports_dir: Path = Field(default=Path("reports"), alias="CAIRN_REPORTS_DIR")

    def ensure_dirs(self) -> None:
        self.cairn_data_dir.mkdir(parents=True, exist_ok=True)
        (self.cairn_data_dir / "cache" / "bars").mkdir(parents=True, exist_ok=True)
        self.cairn_reports_dir.mkdir(parents=True, exist_ok=True)


class SymbolEntry(BaseModel):
    symbol: str
    name: str = ""
    tradeable: bool = True
    session: TradeSessionFilter | None = None


class MarketGroupConfig(BaseModel):
    execution: str = "signal_only"
    session: TradeSessionFilter = TradeSessionFilter.INTRADAY
    symbols: list[SymbolEntry] = Field(default_factory=list)


class UniverseDefaults(BaseModel):
    default_period: Period = Period.MIN_1
    warmup_bars: int = 200


class UniverseConfig(BaseModel):
    defaults: UniverseDefaults = Field(default_factory=UniverseDefaults)
    markets: dict[Market, MarketGroupConfig] = Field(default_factory=dict)

    def all_symbols(self) -> list[tuple[str, Market, TradeSessionFilter, bool]]:
        out: list[tuple[str, Market, TradeSessionFilter, bool]] = []
        for market, group in self.markets.items():
            for entry in group.symbols:
                sess = entry.session or group.session
                out.append((entry.symbol.upper(), market, sess, entry.tradeable))
        return out


class StrategyInstanceConfig(BaseModel):
    name: str
    type: str
    enabled: bool = True
    period: Period = Period.MIN_1
    symbols: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


class StrategiesConfig(BaseModel):
    strategies: list[StrategyInstanceConfig] = Field(default_factory=list)


def load_universe(path: Path | str = "config/universe.yaml") -> UniverseConfig:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return UniverseConfig.model_validate(raw)


def load_strategies_config(path: Path | str = "config/strategies.yaml") -> StrategiesConfig:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return StrategiesConfig.model_validate(raw)
