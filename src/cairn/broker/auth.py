"""Longbridge SDK 5.5.0 authentication, OAuth registration, config builder, and enum mappers."""

from __future__ import annotations

import os
import webbrowser
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from longbridge.openapi import (
    AdjustType,
    Candlestick,
    Config,
    HttpClient,
    Language,
    OAuthBuilder,
    Period as LbPeriod,
    PushCandlestickMode,
    QuoteTransport,
    TradeSessions,
)

from cairn.core.config import CairnSettings
from cairn.core.errors import AuthRequiredError
from cairn.core.models import Bar, ExecutionMode, Market, Period, TradeSessionFilter, normalize_volume

OAUTH_REGISTER_URLS = {
    "cn": "https://openapi.longbridge.cn/oauth2/register",
    "global": "https://openapi.longbridge.com/oauth2/register",
}

PERIOD_TO_LB: dict[Period, Any] = {
    Period.MIN_1: LbPeriod.Min_1,
    Period.MIN_5: LbPeriod.Min_5,
    Period.MIN_15: LbPeriod.Min_15,
    Period.MIN_30: LbPeriod.Min_30,
    Period.MIN_60: LbPeriod.Min_60,
    Period.DAY: LbPeriod.Day,
    Period.WEEK: LbPeriod.Week,
    Period.MONTH: LbPeriod.Month,
}

SESSION_TO_LB: dict[TradeSessionFilter, Any] = {
    TradeSessionFilter.INTRADAY: TradeSessions.Intraday,
    TradeSessionFilter.ALL: TradeSessions.All,
}


def to_lb_period(period: Period) -> Any:
    return PERIOD_TO_LB[period]


def to_lb_session(session: TradeSessionFilter) -> Any:
    return SESSION_TO_LB[session]


def from_lb_candlestick(symbol: str, period: Period, candle: Candlestick) -> Bar:
    """Convert Longbridge Candlestick object into unified Cairn Bar (CN volume lots -> shares)."""
    sym = symbol.upper()
    market = Market.from_symbol(sym)
    ts: datetime = candle.timestamp
    if ts.tzinfo is None:
        # Longbridge Python SDK 5.5 emits naive datetime in local OS timezone -> convert accurately to UTC
        ts = ts.astimezone(timezone.utc)
    else:
        ts = ts.astimezone(timezone.utc)

    raw_vol = int(candle.volume)
    norm_vol = normalize_volume(market, raw_vol)
    sess_name = str(getattr(candle, "trade_session", "Intraday"))
    # Normalize enum string representations like "TradeSession.Intraday" -> "Intraday"
    if "." in sess_name:
        sess_name = sess_name.rsplit(".", maxsplit=1)[-1]

    return Bar(
        symbol=sym,
        market=market,
        period=period,
        timestamp=ts,
        open=float(candle.open),
        high=float(candle.high),
        low=float(candle.low),
        close=float(candle.close),
        volume=norm_vol,
        raw_volume=raw_vol,
        turnover=float(candle.turnover),
        session=sess_name,
    )


def _to_utc_optional(ts: Any) -> datetime | None:
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc)
    return None


def resolve_effective_quote(quote: Any) -> dict[str, Any]:
    """Extract regular and extended-hours (Pre / Post / Overnight) pricing from a Longbridge SecurityQuote.

    Returns the freshest active price across regular + extended sessions while preserving
    the regular `last_done` / `prev_close` fields so callers can decide whether to use
    regular-only or extended-hours reference pricing.
    """
    reg_px = float(getattr(quote, "last_done", 0.0) or 0.0)
    prev_close = float(getattr(quote, "prev_close", 0.0) or 0.0)
    reg_ts = _to_utc_optional(getattr(quote, "timestamp", None))

    ext_candidates: list[tuple[datetime, str, float, float, str]] = []
    for attr, label in (
        ("pre_market_quote", "Pre"),
        ("post_market_quote", "Post"),
        ("overnight_quote", "Overnight"),
    ):
        sub = getattr(quote, attr, None)
        if sub is None:
            continue
        sub_px = float(getattr(sub, "last_done", 0.0) or 0.0)
        if sub_px <= 0.0:
            continue
        sub_ts = _to_utc_optional(getattr(sub, "timestamp", None))
        sub_prev = float(getattr(sub, "prev_close", 0.0) or 0.0) or reg_px or prev_close
        ts_key = sub_ts or datetime.min.replace(tzinfo=timezone.utc)
        ext_candidates.append((ts_key, label, sub_px, sub_prev, str(getattr(sub, "timestamp", ""))))

    effective_px = reg_px if reg_px > 0.0 else prev_close
    active_session = "Intraday"
    ext_price: float | None = None
    ext_prev_close: float | None = None
    ext_session: str | None = None
    ext_ts_str: str | None = None

    if ext_candidates:
        ext_candidates.sort(key=lambda item: item[0])
        latest_ts, label, sub_px, sub_prev, raw_ts = ext_candidates[-1]
        ext_price = sub_px
        ext_prev_close = sub_prev
        ext_session = label
        ext_ts_str = raw_ts
        if reg_ts is None or latest_ts >= reg_ts:
            effective_px = sub_px
            active_session = label

    return {
        "effective_price": effective_px,
        "active_session": active_session,
        "regular_price": reg_px,
        "prev_close": prev_close,
        "extended_price": ext_price,
        "extended_prev_close": ext_prev_close,
        "extended_session": ext_session,
        "extended_timestamp_str": ext_ts_str,
    }


async def register_oauth_client(
    client_name: str = "Cairn Quant",
    region: str = "global",
) -> str:
    """Dynamically register an OAuth 2.0 public client with Longbridge OpenAPI."""
    url = OAUTH_REGISTER_URLS["cn"] if region.lower() == "cn" else OAUTH_REGISTER_URLS["global"]
    payload = {
        "client_name": client_name,
        "redirect_uris": ["http://localhost:60355/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
    client_id = str(data["client_id"])
    return client_id


def persist_env_vars(env_path: Path, updates: dict[str, str]) -> None:
    """Safely insert or update multiple KEY=VALUE lines in a .env file atomically."""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        matched_key: str | None = None
        for key in list(remaining):
            if line.startswith(f"{key}="):
                matched_key = key
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = env_path.with_name(f".{env_path.name}.tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.replace(tmp_path, env_path)


def persist_env_var(env_path: Path, key: str, value: str) -> None:
    """Safely insert or update a single KEY=VALUE line in a .env file."""
    persist_env_vars(env_path, {key: value})


def oauth_token_cache_path(client_id: str) -> Path:
    """Return Longbridge SDK 5.5.0 local OAuth token cache file path for a client_id."""
    return Path.home() / ".longbridge" / "openapi" / "tokens" / client_id.strip()


def has_cached_oauth_token(client_id: str) -> bool:
    """Return True if a local cached OAuth token exists for `client_id`."""
    cid = client_id.strip()
    if not cid:
        return False
    p = oauth_token_cache_path(cid)
    return p.is_file() and p.stat().st_size > 0


def validate_execution_auth_safety(settings: CairnSettings, mode: ExecutionMode) -> None:
    """Hard guardrail against Longbridge's OAuth paper-trading footgun.

    Official warning: under OAuth, `enable_papertrading=True` is ignored by the server
    and routes silently to the LIVE account. Therefore PAPER mode MUST use a dedicated
    paper-account API key / access token pair, never OAuth.
    """
    if mode == ExecutionMode.PAPER and settings.cairn_auth_mode.lower() == "oauth":
        raise RuntimeError(
            "安全拦截：Longbridge 在 OAuth 认证模式下服务端会忽略 papertrading 开关，"
            "将请求直接打到实盘账户！启用 PAPER 模拟盘模式时，必须在 .env 中设置 "
            "CAIRN_AUTH_MODE=token 并填入模拟账户专属 LONGBRIDGE_ACCESS_TOKEN。"
        )
    if mode == ExecutionMode.LIVE and not settings.cairn_confirm_member_id.strip():
        raise RuntimeError(
            "安全拦截：开启 LIVE 实盘模式必须在 .env 中显式配置 CAIRN_CONFIRM_MEMBER_ID "
            "并在启动时与当前登录账户 Member ID 逐字比对通过。"
        )


def _apply_region_env(settings: CairnSettings) -> None:
    if settings.longbridge_region.strip():
        os.environ["LONGBRIDGE_REGION"] = settings.longbridge_region.strip().lower()


async def build_sdk_config_and_http(
    settings: CairnSettings,
    *,
    use_http_pull: bool = True,
    push_confirmed: bool = True,
    enable_print_packages: bool = False,
    execution_mode: ExecutionMode | None = None,
    allow_interactive_oauth: bool = True,
    on_auth_url: Callable[[str], None] | None = None,
) -> tuple[Config, HttpClient]:
    """Build Longbridge SDK Config and raw HttpClient using OAuth or API-Key mode.

    When `use_http_pull=True`, pull commands (sync/doctor) use `QuoteTransport.Http`
    so they never open or disrupt a running `cairn monitor` WebSocket connection.
    When `allow_interactive_oauth=False`, raises `AuthRequiredError` instead of
    blocking for an interactive browser OAuth flow.
    """
    mode = execution_mode or settings.cairn_execution_mode
    validate_execution_auth_safety(settings, mode)
    _apply_region_env(settings)

    transport = QuoteTransport.Http if use_http_pull else QuoteTransport.WebSocket
    push_mode = PushCandlestickMode.Confirmed if push_confirmed else PushCandlestickMode.Realtime
    auth_mode = settings.cairn_auth_mode.lower().strip()

    if auth_mode == "token":
        if not (
            settings.longbridge_app_key
            and settings.longbridge_app_secret
            and settings.longbridge_access_token
        ):
            raise AuthRequiredError(
                "Token 认证模式缺少 App Key / App Secret / Access Token，请先完成 Longbridge 凭证配置。",
                reason="missing_token_credentials",
            )
        cfg = Config.from_apikey(
            app_key=settings.longbridge_app_key,
            app_secret=settings.longbridge_app_secret,
            access_token=settings.longbridge_access_token,
            language=Language.ZH_CN,
            enable_overnight=settings.longbridge_enable_overnight,
            push_candlestick_mode=push_mode,
            enable_print_quote_packages=enable_print_packages,
            enable_papertrading=(mode == ExecutionMode.PAPER),
            quote_transport=transport,
        )
        http_cli = HttpClient.from_apikey(
            app_key=settings.longbridge_app_key,
            app_secret=settings.longbridge_app_secret,
            access_token=settings.longbridge_access_token,
        )
        return cfg, http_cli

    # Default: OAuth 2.0
    client_id = settings.cairn_oauth_client_id.strip()
    if not client_id:
        raise AuthRequiredError(
            "尚未注册 Longbridge OAuth 客户端，请先完成一键授权连接。",
            reason="missing_oauth_client_id",
        )

    if not allow_interactive_oauth and not has_cached_oauth_token(client_id):
        raise AuthRequiredError(
            "Longbridge OAuth 尚未完成浏览器授权或令牌已失效，请点击授权连接。",
            reason="oauth_authorization_required",
        )

    def _default_on_auth_url(url: str) -> None:
        print(f"\n[Cairn OAuth] 请在浏览器打开以下链接完成授权：\n  {url}\n")
        try:
            webbrowser.open(url)
        except Exception:
            pass

    cb = on_auth_url or _default_on_auth_url
    oauth = await OAuthBuilder(client_id).build_async(cb)
    cfg = Config.from_oauth(
        oauth,
        language=Language.ZH_CN,
        enable_overnight=settings.longbridge_enable_overnight,
        push_candlestick_mode=push_mode,
        enable_print_quote_packages=enable_print_packages,
        quote_transport=transport,
    )
    http_cli = HttpClient.from_oauth(oauth)
    return cfg, http_cli


__all__ = [
    "AdjustType",
    "AuthRequiredError",
    "build_sdk_config_and_http",
    "from_lb_candlestick",
    "has_cached_oauth_token",
    "oauth_token_cache_path",
    "persist_env_var",
    "persist_env_vars",
    "register_oauth_client",
    "resolve_effective_quote",
    "to_lb_period",
    "to_lb_session",
    "validate_execution_auth_safety",
]
