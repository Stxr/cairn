"""Configuration loading and ~/.cairn home management.

Directory layout (default `CAIRN_HOME=~/.cairn`):
    ~/.cairn/
    ├── .env                  # Longbridge / Feishu credentials and runtime flags
    ├── config/
    │   ├── universe.yaml     # HK / US / CN watchlist and trading sessions
    │   └── strategies.yaml   # Enabled strategy instances and parameters
    ├── data/
    │   ├── cairn_state.sqlite
    │   ├── daemon.json
    │   └── cache/bars/...    # Zstd Parquet minute-bar cache
    ├── logs/
    │   └── cairn-daemon.log
    └── reports/              # Backtest HTML reports
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from cairn.core.models import ExecutionMode, Market, Period, TradeSessionFilter

DEFAULT_UNIVERSE_YAML = """\
defaults:
  default_period: "1m"
  warmup_bars: 200

markets:
  HK:
    execution: auto
    session: intraday
    symbols:
      - symbol: "700.HK"
        name: "腾讯控股"

  US:
    execution: auto
    session: intraday
    symbols:
      - symbol: "AAPL.US"
        name: "Apple Inc."

  CN:
    execution: signal_only
    session: intraday
    symbols:
      - symbol: "600519.SH"
        name: "贵州茅台"
      - symbol: "510300.SH"
        name: "沪深300ETF"
"""

DEFAULT_STRATEGIES_YAML = """\
strategies:
  - name: "ema_cross_fast"
    type: "ema_cross"
    enabled: true
    period: "1m"
    symbols:
      - "700.HK"
      - "AAPL.US"
      - "600519.SH"
      - "510300.SH"
    params:
      fast_period: 9
      slow_period: 21
      vol_ma_period: 20
      min_vol_ratio: 1.0

  - name: "rsi_reversion_1m"
    type: "rsi_reversion"
    enabled: true
    period: "1m"
    symbols:
      - "700.HK"
      - "AAPL.US"
      - "600519.SH"
      - "510300.SH"
    params:
      rsi_period: 14
      oversold: 30.0
      overbought: 70.0
      bb_period: 20
      bb_std: 2.0
"""

DEFAULT_ENV_TEMPLATE = """\
# Cairn configuration (~/.cairn/.env)
CAIRN_AUTH_MODE=oauth
CAIRN_OAUTH_CLIENT_ID=
LONGBRIDGE_REGION=
LONGBRIDGE_ENABLE_OVERNIGHT=true

CAIRN_EXECUTION_MODE=signal_only
CAIRN_CONFIRM_MEMBER_ID=
CAIRN_US_OUTSIDE_RTH=RTH_ONLY
CAIRN_US_OVERNIGHT_MAX_NOTIONAL=3000
CAIRN_MONTHLY_QUOTA_BUDGET=380

CAIRN_NOTIFY_CONSOLE=true
CAIRN_NOTIFY_MACOS=true
CAIRN_FEISHU_APP_ID=
CAIRN_FEISHU_APP_SECRET=
CAIRN_FEISHU_RECEIVE_ID=
CAIRN_FEISHU_RECEIVE_ID_TYPE=auto
CAIRN_FEISHU_DOMAIN=feishu
CAIRN_FEISHU_WS_ENABLED=true
CAIRN_FEISHU_AUTO_SYNC_COMMANDS=true
CAIRN_FEISHU_ALLOWED_OPEN_IDS=
CAIRN_SIGNAL_COOLDOWN_SECONDS=300

CAIRN_WEIXIN_ENABLED=true
CAIRN_WEIXIN_BASE_URL=https://ilinkai.weixin.qq.com
CAIRN_WEIXIN_BOT_TYPE=3

CAIRN_MACRO_WATCH_SYMBOLS=159915.SZ
CAIRN_MACRO_BUY_ONLY=false

CAIRN_AI_PROVIDER=gemini
GEMINI_API_KEY=
GEMINI_MODEL=gemini-4-neon
CAIRN_AI_THINKING_LEVEL=medium

TUSHARE_ENABLED=true
TUSHARE_TOKEN=
TUSHARE_HTTP_URL=https://api.tushare.pro

JIN10_MCP_ENABLED=true
JIN10_MCP_URL=https://mcp.jin10.com/mcp
JIN10_MCP_TOKEN=
JIN10_DAILY_TOOL_BUDGET=1450

CAIRN_BACKUP_REMOTE=gdrive:cairn-backup
CAIRN_BACKUP_INTERVAL_HOURS=6

CAIRN_DATA_DIR=data
CAIRN_LOGS_DIR=logs
CAIRN_REPORTS_DIR=reports
"""


def resolve_cairn_home(home: Path | str | None = None) -> Path:
    """Resolve Cairn's canonical home directory (`CAIRN_HOME` env or `~/.cairn`)."""
    if home is not None:
        return Path(home).expanduser().resolve()
    env_home = os.environ.get("CAIRN_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".cairn").resolve()


def _is_cairn_repo(path: Path) -> bool:
    return (path / "pyproject.toml").is_file() and (path / "src" / "cairn" / "__init__.py").is_file()


def find_repo_root() -> Path | None:
    """Locate the currently installed editable package's source repository root (via `__file__`)."""
    candidate = Path(__file__).resolve().parents[3]
    if _is_cairn_repo(candidate):
        return candidate
    return None


def find_cwd_repo_root(start: Path | None = None) -> Path | None:
    """Walk upward from `start` (default CWD) to detect a Cairn repo / git worktree."""
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if _is_cairn_repo(candidate):
            return candidate
    return None


def _seed_file(dst: Path, repo_src: Path | None, fallback_text: str, *, overwrite: bool = False, mode: int | None = None) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    existed = dst.exists()
    if existed and not overwrite:
        return "exists"
    if repo_src is not None and repo_src.exists():
        shutil.copy2(repo_src, dst)
    else:
        dst.write_text(fallback_text, encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(dst, mode)
        except OSError:
            pass
    return "overwritten" if existed else "created"


def init_cairn_home(home: Path | str | None = None, *, overwrite: bool = False) -> tuple[Path, dict[str, str]]:
    """Initialize `~/.cairn` directory structure and default config files without clobbering existing ones."""
    root = resolve_cairn_home(home)
    for sub in ("config", "data/cache/bars", "logs", "reports"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    repo = find_repo_root()
    statuses = {
        ".env": _seed_file(
            root / ".env",
            (repo / ".env.example") if repo else None,
            DEFAULT_ENV_TEMPLATE,
            overwrite=overwrite,
            mode=0o600,
        ),
        "config/universe.yaml": _seed_file(
            root / "config" / "universe.yaml",
            (repo / "config" / "universe.yaml") if repo else None,
            DEFAULT_UNIVERSE_YAML,
            overwrite=overwrite,
        ),
        "config/strategies.yaml": _seed_file(
            root / "config" / "strategies.yaml",
            (repo / "config" / "strategies.yaml") if repo else None,
            DEFAULT_STRATEGIES_YAML,
            overwrite=overwrite,
        ),
    }
    return root, statuses


class CairnSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Canonical Cairn home (defaults to ~/.cairn or CAIRN_HOME)
    cairn_home: Path = Field(default_factory=resolve_cairn_home, alias="CAIRN_HOME")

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
    # US extended-hours order routing: RTH_ONLY (default safe) | ANY_TIME | OVERNIGHT
    cairn_us_outside_rth: str = Field(default="RTH_ONLY", alias="CAIRN_US_OUTSIDE_RTH")
    cairn_us_overnight_max_notional: float = Field(default=3_000.0, alias="CAIRN_US_OVERNIGHT_MAX_NOTIONAL")
    # Isolate legacy monitor_strategies (QuoteHub / MacroSignalService) to local SQLite shadow ledger
    # by default so they never interfere with dedicated PaperPortfolioRebalancer broker positions.
    cairn_legacy_strategies_broker_exec: bool = Field(
        default=False,
        alias="CAIRN_LEGACY_STRATEGIES_BROKER_EXEC",
    )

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
    cairn_feishu_auto_sync_commands: bool = Field(default=True, alias="CAIRN_FEISHU_AUTO_SYNC_COMMANDS")
    cairn_feishu_allowed_open_ids: str = Field(default="", alias="CAIRN_FEISHU_ALLOWED_OPEN_IDS")
    # Optional legacy custom group webhook fallback
    cairn_feishu_webhook_url: str = Field(default="", alias="CAIRN_FEISHU_WEBHOOK_URL")
    cairn_feishu_secret: str = Field(default="", alias="CAIRN_FEISHU_SECRET")
    cairn_signal_cooldown_seconds: int = Field(default=300, alias="CAIRN_SIGNAL_COOLDOWN_SECONDS")

    # Native Tencent Weixin iLink channel (zero OpenClaw dependency)
    cairn_weixin_enabled: bool = Field(default=True, alias="CAIRN_WEIXIN_ENABLED")
    cairn_weixin_base_url: str = Field(default="https://ilinkai.weixin.qq.com", alias="CAIRN_WEIXIN_BASE_URL")
    cairn_weixin_bot_type: str = Field(default="3", alias="CAIRN_WEIXIN_BOT_TYPE")

    # Post-close D1 Five-Pillar Macro All-Weather signal watch list
    cairn_macro_watch_symbols: str = Field(default="159915.SZ", alias="CAIRN_MACRO_WATCH_SYMBOLS")
    cairn_macro_buy_only: bool = Field(default=False, alias="CAIRN_MACRO_BUY_ONLY")

    # Pluggable AI provider (default: gemini / gemini-4-neon / medium thinking)
    cairn_ai_provider: str = Field(default="gemini", alias="CAIRN_AI_PROVIDER")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-4-neon", alias="GEMINI_MODEL")
    cairn_ai_thinking_level: str = Field(default="medium", alias="CAIRN_AI_THINKING_LEVEL")

    # Optional Tushare / compatible HTTP proxy (for A-share macro, ETF shares, long-horizon daily/min archives)
    tushare_enabled: bool = Field(default=True, alias="TUSHARE_ENABLED")
    tushare_token: str = Field(default="", alias="TUSHARE_TOKEN")
    tushare_http_url: str = Field(default="https://api.tushare.pro", alias="TUSHARE_HTTP_URL")

    # Optional Jin10 Financial Data MCP service (7x24 flash wire, deep articles, economic calendar, macro quotes)
    jin10_mcp_enabled: bool = Field(default=True, alias="JIN10_MCP_ENABLED")
    jin10_mcp_url: str = Field(default="https://mcp.jin10.com/mcp", alias="JIN10_MCP_URL")
    jin10_mcp_token: str = Field(default="", alias="JIN10_MCP_TOKEN")
    jin10_daily_tool_budget: int = Field(default=1450, alias="JIN10_DAILY_TOOL_BUDGET")

    # Optional Cloud Backup (rclone -> Google Drive incremental backup + macOS launchd schedule)
    cairn_backup_remote: str = Field(default="gdrive:cairn-backup", alias="CAIRN_BACKUP_REMOTE")
    cairn_backup_interval_hours: int = Field(default=6, alias="CAIRN_BACKUP_INTERVAL_HOURS")

    # Paths (relative paths resolve against cairn_home, never arbitrary CWD)
    cairn_data_dir: Path = Field(default=Path("data"), alias="CAIRN_DATA_DIR")
    cairn_logs_dir: Path = Field(default=Path("logs"), alias="CAIRN_LOGS_DIR")
    cairn_reports_dir: Path = Field(default=Path("reports"), alias="CAIRN_REPORTS_DIR")

    @model_validator(mode="after")
    def _resolve_paths(self) -> CairnSettings:
        home = self.cairn_home.expanduser().resolve()
        self.cairn_home = home
        for attr in ("cairn_data_dir", "cairn_logs_dir", "cairn_reports_dir"):
            raw = getattr(self, attr).expanduser()
            resolved = raw.resolve() if raw.is_absolute() else (home / raw).resolve()
            setattr(self, attr, resolved)
        return self

    @property
    def env_file_path(self) -> Path:
        return self.cairn_home / ".env"

    @property
    def config_dir(self) -> Path:
        return self.cairn_home / "config"

    @property
    def universe_file(self) -> Path:
        return self.config_dir / "universe.yaml"

    @property
    def strategies_file(self) -> Path:
        return self.config_dir / "strategies.yaml"

    def ensure_dirs(self) -> None:
        self.cairn_home.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cairn_data_dir.mkdir(parents=True, exist_ok=True)
        (self.cairn_data_dir / "cache" / "bars").mkdir(parents=True, exist_ok=True)
        self.cairn_logs_dir.mkdir(parents=True, exist_ok=True)
        self.cairn_reports_dir.mkdir(parents=True, exist_ok=True)

        # Auto-seed default YAML templates if missing so commands work from any directory
        repo = find_repo_root()
        if not self.universe_file.exists():
            _seed_file(
                self.universe_file,
                (repo / "config" / "universe.yaml") if repo else None,
                DEFAULT_UNIVERSE_YAML,
            )
        if not self.strategies_file.exists():
            _seed_file(
                self.strategies_file,
                (repo / "config" / "strategies.yaml") if repo else None,
                DEFAULT_STRATEGIES_YAML,
            )


def load_settings(home: Path | str | None = None) -> CairnSettings:
    """Load `CairnSettings` anchored to `CAIRN_HOME` (default `~/.cairn`)."""
    resolved_home = resolve_cairn_home(home)
    env_path = resolved_home / ".env"
    return CairnSettings(_env_file=env_path if env_path.exists() else None, CAIRN_HOME=resolved_home)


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


def load_universe(path: Path | str | None = None) -> UniverseConfig:
    target = Path(path) if path is not None else (resolve_cairn_home() / "config" / "universe.yaml")
    with open(target, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return UniverseConfig.model_validate(raw)


def save_universe(uni: UniverseConfig, path: Path | str | None = None) -> Path:
    """Atomically persist `UniverseConfig` to YAML using temp-file + `os.replace`."""
    target = Path(path) if path is not None else (resolve_cairn_home() / "config" / "universe.yaml")
    target.parent.mkdir(parents=True, exist_ok=True)

    markets_payload: dict[str, Any] = {}
    ordered_markets: list[Market] = [Market.HK, Market.US, Market.CN]
    for mkt in uni.markets:
        if mkt not in ordered_markets:
            ordered_markets.append(mkt)

    for mkt in ordered_markets:
        grp = uni.markets.get(mkt)
        if grp is None:
            continue
        sym_rows: list[dict[str, Any]] = []
        for entry in grp.symbols:
            row: dict[str, Any] = {"symbol": entry.symbol.strip().upper()}
            if entry.name:
                row["name"] = entry.name
            if not entry.tradeable:
                row["tradeable"] = False
            if entry.session is not None:
                row["session"] = entry.session.value
            sym_rows.append(row)
        markets_payload[mkt.value] = {
            "execution": "signal_only" if mkt == Market.CN else grp.execution,
            "session": grp.session.value,
            "symbols": sym_rows,
        }

    payload: dict[str, Any] = {
        "defaults": {
            "default_period": uni.defaults.default_period.value,
            "warmup_bars": int(uni.defaults.warmup_bars),
        },
        "markets": markets_payload,
    }
    text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    tmp = target.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_strategies_config(path: Path | str | None = None) -> StrategiesConfig:
    target = Path(path) if path is not None else (resolve_cairn_home() / "config" / "strategies.yaml")
    with open(target, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return StrategiesConfig.model_validate(raw)
