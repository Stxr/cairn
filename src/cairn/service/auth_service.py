"""Unified Longbridge authentication, OAuth web/CLI flow manager, .env hot-reload, and Doctor diagnostics."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from longbridge.openapi import AsyncQuoteContext, AsyncTradeContext, Config, HttpClient, OAuthBuilder

from cairn.broker.auth import (
    build_sdk_config_and_http,
    has_cached_oauth_token,
    oauth_token_cache_path,
    persist_env_vars,
    register_oauth_client,
)
from cairn.core.config import CairnSettings
from cairn.core.errors import AuthRequiredError
from cairn.core.models import ExecutionMode
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore


@dataclass
class OAuthFlowState:
    status: str = "idle"  # idle | registering | waiting_authorization | authenticated | failed
    auth_url: str | None = None
    error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "auth_url": self.auth_url,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


def _mask_id(raw: str) -> str:
    s = raw.strip()
    if len(s) <= 8:
        return "***" if s else ""
    return f"{s[:4]}…{s[-4:]}"


class AuthService:
    """Shared authentication & diagnostics service across CLI, Web, and Feishu Bot.

    Responsibilities:
    - Manage `.env` persistence and in-memory hot-reload of `CairnSettings`.
    - Run one-click OAuth 2.0 client registration + non-blocking browser authorization flow
      so Web UI can render the authorization link and auto-detect completion without terminal steps.
    - Support Token mode configuration (`CAIRN_AUTH_MODE=token`) without ever leaking secrets.
    - Provide structured `run_doctor()` diagnostics shared by `cairn doctor` and `/api/auth/doctor`.
    """

    def __init__(
        self,
        *,
        settings: CairnSettings,
        state_db: StateDatabase,
        store: MarketDataStore,
        env_path: Path | None = None,
        on_credentials_changed: Callable[[], None] | None = None,
        register_fn: Callable[[str, str], Awaitable[str]] | None = None,
        oauth_runner_fn: Callable[[str, Callable[[str], None]], Awaitable[Any]] | None = None,
        sdk_builder_fn: Callable[..., Awaitable[tuple[Config, HttpClient]]] | None = None,
        doctor_runner_fn: Callable[[bool], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.settings = settings
        self.state_db = state_db
        self.store = store
        self.env_path = env_path if env_path is not None else settings.env_file_path
        self._on_credentials_changed = on_credentials_changed
        self._register_fn = register_fn or (
            lambda name, region: register_oauth_client(client_name=name, region=region)
        )
        self._oauth_runner_fn = oauth_runner_fn or self._default_oauth_runner
        self._sdk_builder_fn = sdk_builder_fn or build_sdk_config_and_http
        self._doctor_runner_fn = doctor_runner_fn

        self._flow = OAuthFlowState()
        self._flow_task: asyncio.Task[None] | None = None
        self._flow_lock = asyncio.Lock()

        # Preserve caller-injected directories across `.env` reloads (important for tests/custom paths)
        self._fixed_home = settings.cairn_home
        self._fixed_data_dir = settings.cairn_data_dir
        self._fixed_logs_dir = settings.cairn_logs_dir
        self._fixed_reports_dir = settings.cairn_reports_dir

    @staticmethod
    async def _default_oauth_runner(client_id: str, on_url: Callable[[str], None]) -> Any:
        return await OAuthBuilder(client_id).build_async(on_url)

    def reload_settings(self) -> CairnSettings:
        """Reload CairnSettings from `.env` into memory without restarting the server."""
        fresh = CairnSettings(
            _env_file=self.env_path if self.env_path.exists() else None,  # type: ignore[call-arg]
            CAIRN_HOME=self._fixed_home,
        )
        fresh.cairn_data_dir = self._fixed_data_dir
        fresh.cairn_logs_dir = self._fixed_logs_dir
        fresh.cairn_reports_dir = self._fixed_reports_dir
        self.settings = fresh
        if self._on_credentials_changed is not None:
            self._on_credentials_changed()
        return fresh

    def get_status(self) -> dict[str, Any]:
        """Return safe authentication & readiness state (never exposes raw secrets/tokens)."""
        s = self.settings
        auth_mode = s.cairn_auth_mode.lower().strip() or "oauth"
        if auth_mode == "token":
            configured = bool(
                s.longbridge_app_key.strip()
                and s.longbridge_app_secret.strip()
                and s.longbridge_access_token.strip()
            )
            token_cached = configured
            client_id_hint = _mask_id(s.longbridge_app_key)
        else:
            cid = s.cairn_oauth_client_id.strip()
            configured = bool(cid)
            token_cached = has_cached_oauth_token(cid)
            client_id_hint = _mask_id(cid)

        ready = configured and token_cached
        flow_dict = self._flow.to_dict()
        # If token appeared externally (e.g. via CLI), reflect ready state cleanly
        if ready and flow_dict["status"] == "idle":
            flow_dict["status"] = "authenticated"

        return {
            "auth_mode": auth_mode,
            "configured": configured,
            "token_cached": token_cached,
            "ready": ready,
            "client_id_hint": client_id_hint,
            "region": s.longbridge_region.strip() or "auto",
            "enable_overnight": bool(s.longbridge_enable_overnight),
            "execution_mode": s.cairn_execution_mode.value,
            "cn_hard_locked": True,
            "tushare_enabled": bool(s.tushare_enabled),
            "tushare_token_configured": bool(s.tushare_token.strip() or os.environ.get("TUSHARE_TOKEN", "").strip()),
            "jin10_enabled": bool(s.jin10_mcp_enabled),
            "jin10_token_configured": bool(s.jin10_mcp_token.strip() or os.environ.get("JIN10_MCP_TOKEN", "").strip()),
            "oauth_flow": flow_dict,
        }

    async def register_and_save_oauth_client(
        self,
        *,
        client_name: str = "Cairn Quant",
        region: str = "global",
    ) -> str:
        """Register a dedicated Longbridge OAuth public client and persist it to `.env`."""
        reg_region = "cn" if region.lower().strip() == "cn" else "global"
        client_id = await self._register_fn(client_name, reg_region)
        updates = {
            "CAIRN_AUTH_MODE": "oauth",
            "CAIRN_OAUTH_CLIENT_ID": client_id,
        }
        if region.lower().strip() in ("cn", "hk", "global"):
            updates["LONGBRIDGE_REGION"] = region.lower().strip()
        persist_env_vars(self.env_path, updates)
        self.reload_settings()
        return client_id

    async def start_oauth_flow(
        self,
        *,
        region: str = "global",
        client_name: str = "Cairn Quant",
        force_reauth: bool = False,
    ) -> dict[str, Any]:
        """One-click OAuth setup: auto-register client if absent, then start async browser flow.

        Returns immediately once either `auth_url` is available (`waiting_authorization`)
        or the cached token succeeds directly (`authenticated`).
        """
        async with self._flow_lock:
            # If already waiting for user click in browser, return existing URL idempotently
            if (
                not force_reauth
                and self._flow_task is not None
                and not self._flow_task.done()
                and self._flow.status == "waiting_authorization"
                and self._flow.auth_url
            ):
                return self.get_status()

            # Cancel previous unfinished flow if re-starting
            if self._flow_task is not None and not self._flow_task.done():
                self._flow_task.cancel()
                try:
                    await self._flow_task
                except BaseException:
                    pass
                self._flow_task = None

            now_iso = datetime.now(timezone.utc).isoformat()
            self._flow = OAuthFlowState(status="registering", started_at=now_iso)

            # Update region preference & ensure OAuth client_id exists
            cid = self.settings.cairn_oauth_client_id.strip()
            if not cid or self.settings.cairn_auth_mode.lower().strip() != "oauth":
                if not cid:
                    try:
                        cid = await self.register_and_save_oauth_client(
                            client_name=client_name,
                            region=region,
                        )
                    except Exception as exc:
                        self._flow = OAuthFlowState(
                            status="failed",
                            error=f"OAuth 客户端自动注册失败：{exc}",
                            started_at=now_iso,
                        )
                        return self.get_status()
                else:
                    updates = {"CAIRN_AUTH_MODE": "oauth"}
                    if region.lower().strip() in ("cn", "hk", "global"):
                        updates["LONGBRIDGE_REGION"] = region.lower().strip()
                    persist_env_vars(self.env_path, updates)
                    self.reload_settings()
            elif region.lower().strip() in ("cn", "hk", "global"):
                persist_env_vars(self.env_path, {"LONGBRIDGE_REGION": region.lower().strip()})
                self.reload_settings()

            if force_reauth:
                tok_file = oauth_token_cache_path(cid)
                if tok_file.exists():
                    try:
                        tok_file.unlink()
                    except OSError:
                        pass

            ready_signal = asyncio.Event()

            def _on_url(url: str) -> None:
                self._flow.status = "waiting_authorization"
                self._flow.auth_url = url
                self._flow.error = None
                ready_signal.set()

            async def _runner() -> None:
                try:
                    await self._oauth_runner_fn(cid, _on_url)
                    self._flow.status = "authenticated"
                    self._flow.auth_url = None
                    self._flow.error = None
                    self._flow.completed_at = datetime.now(timezone.utc).isoformat()
                    if self._on_credentials_changed is not None:
                        self._on_credentials_changed()
                except asyncio.CancelledError:
                    self._flow = OAuthFlowState(status="idle")
                    raise
                except Exception as exc:
                    self._flow.status = "failed"
                    self._flow.error = str(exc)
                finally:
                    ready_signal.set()

            self._flow_task = asyncio.create_task(_runner(), name="cairn-oauth-flow")

        # Wait briefly outside lock for either auth_url emission or instant token reuse
        try:
            await asyncio.wait_for(ready_signal.wait(), timeout=12.0)
        except asyncio.TimeoutError:
            pass

        return self.get_status()

    async def cancel_oauth_flow(self) -> dict[str, Any]:
        """Cancel an in-progress OAuth authorization flow."""
        async with self._flow_lock:
            if self._flow_task is not None and not self._flow_task.done():
                self._flow_task.cancel()
                try:
                    await self._flow_task
                except BaseException:
                    pass
            self._flow_task = None
            self._flow = OAuthFlowState(status="idle")
        return self.get_status()

    def configure_token_auth(
        self,
        *,
        app_key: str,
        app_secret: str,
        access_token: str,
        region: str = "",
        enable_overnight: bool = True,
    ) -> dict[str, Any]:
        """Save API-Key/Token credentials to `.env` and hot-reload settings."""
        if not (app_key.strip() and app_secret.strip() and access_token.strip()):
            raise AuthRequiredError(
                "App Key、App Secret 与 Access Token 均不能为空。",
                reason="missing_token_credentials",
            )
        updates = {
            "CAIRN_AUTH_MODE": "token",
            "LONGBRIDGE_APP_KEY": app_key.strip(),
            "LONGBRIDGE_APP_SECRET": app_secret.strip(),
            "LONGBRIDGE_ACCESS_TOKEN": access_token.strip(),
            "LONGBRIDGE_ENABLE_OVERNIGHT": "true" if enable_overnight else "false",
        }
        if region.strip().lower() in ("", "cn", "hk", "global"):
            updates["LONGBRIDGE_REGION"] = region.strip().lower()
        persist_env_vars(self.env_path, updates)
        self.reload_settings()
        self._flow = OAuthFlowState(
            status="authenticated",
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        return self.get_status()

    def update_connection_prefs(
        self,
        *,
        region: str | None = None,
        enable_overnight: bool | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, str] = {}
        if region is not None:
            norm = "" if region.strip().lower() == "auto" else region.strip().lower()
            if norm not in ("", "cn", "hk", "global"):
                raise ValueError("region 仅支持 auto | cn | hk | global")
            updates["LONGBRIDGE_REGION"] = norm
        if enable_overnight is not None:
            updates["LONGBRIDGE_ENABLE_OVERNIGHT"] = "true" if enable_overnight else "false"
        if updates:
            persist_env_vars(self.env_path, updates)
            self.reload_settings()
        return self.get_status()

    def update_tushare_config(self, *, enabled: bool) -> dict[str, Any]:
        """Persist `TUSHARE_ENABLED` toggle to `.env` and hot-reload settings without restarting."""
        val = "true" if enabled else "false"
        persist_env_vars(self.env_path, {"TUSHARE_ENABLED": val})
        if "TUSHARE_ENABLED" in os.environ:
            os.environ["TUSHARE_ENABLED"] = val
        self.reload_settings()
        return self.get_status()

    def update_jin10_config(
        self,
        *,
        enabled: bool | None = None,
        token: str | None = None,
        server_url: str | None = None,
        daily_budget: int | None = None,
    ) -> dict[str, Any]:
        """Persist Jin10 MCP settings to `.env` and hot-reload without restarting."""
        updates: dict[str, str] = {}
        if enabled is not None:
            updates["JIN10_MCP_ENABLED"] = "true" if enabled else "false"
        if token is not None:
            cleaned_tok = token.strip()
            if cleaned_tok:
                updates["JIN10_MCP_TOKEN"] = cleaned_tok
        if server_url is not None:
            cleaned_url = server_url.strip()
            if cleaned_url:
                if not cleaned_url.startswith(("http://", "https://")):
                    raise ValueError("Jin10 MCP URL 必须以 http:// 或 https:// 开头")
                updates["JIN10_MCP_URL"] = cleaned_url
        if daily_budget is not None:
            if daily_budget < 10 or daily_budget > 1500:
                raise ValueError("单工具每日安全配额需在 10 ~ 1500 之间")
            updates["JIN10_DAILY_TOOL_BUDGET"] = str(int(daily_budget))
        if updates:
            persist_env_vars(self.env_path, updates)
            for k, v in updates.items():
                if k in os.environ:
                    os.environ[k] = v
            self.reload_settings()
        return self.get_status()

    def update_macro_watch_config(
        self,
        *,
        symbols: list[str] | None = None,
        buy_only: bool | None = None,
    ) -> CairnSettings:
        """Persist D1 Macro All-Weather watch symbols & buy_only filter to `.env` and hot-reload."""
        updates: dict[str, str] = {}
        if symbols is not None:
            cleaned = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
            if not cleaned:
                raise ValueError("监听标的列表不能为空，例如 159915.SZ")
            updates["CAIRN_MACRO_WATCH_SYMBOLS"] = ",".join(cleaned)
        if buy_only is not None:
            updates["CAIRN_MACRO_BUY_ONLY"] = "true" if buy_only else "false"
        if updates:
            persist_env_vars(self.env_path, updates)
            for k, v in updates.items():
                if k in os.environ:
                    os.environ[k] = v
            return self.reload_settings()
        return self.settings

    def update_feishu_config(
        self,
        *,
        app_id: str | None = None,
        app_secret: str | None = None,
        receive_id: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Persist Feishu Self-Built App credentials to `.env` and hot-reload settings."""
        updates: dict[str, str] = {}
        if app_id is not None and app_id.strip():
            updates["CAIRN_FEISHU_APP_ID"] = app_id.strip()
        if app_secret is not None and app_secret.strip():
            updates["CAIRN_FEISHU_APP_SECRET"] = app_secret.strip()
        if receive_id is not None:
            from cairn.notify.lark_bot import parse_receive_ids

            updates["CAIRN_FEISHU_RECEIVE_ID"] = ",".join(parse_receive_ids(receive_id))
        if domain is not None and domain.strip().lower() in ("feishu", "lark"):
            updates["CAIRN_FEISHU_DOMAIN"] = domain.strip().lower()
        if updates:
            persist_env_vars(self.env_path, updates)
            for k, v in updates.items():
                if k in os.environ:
                    os.environ[k] = v
            self.reload_settings()
        return self.get_status()

    def update_ai_config(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> CairnSettings:
        """Persist AI provider / model / thinking_level to `.env` and hot-reload settings."""
        updates: dict[str, str] = {}
        if provider is not None:
            norm_p = provider.strip().lower()
            if norm_p not in ("gemini",):
                raise ValueError(f"不支持的 AI Provider '{provider}'，当前可用: ['gemini']")
            updates["CAIRN_AI_PROVIDER"] = norm_p
        if model is not None:
            norm_m = model.strip()
            if not norm_m:
                raise ValueError("AI 模型名称不能为空")
            if len(norm_m) > 80 or any(ch.isspace() for ch in norm_m):
                raise ValueError("AI 模型名称格式不合法（不应包含空白字符）")
            updates["GEMINI_MODEL"] = norm_m
        if thinking_level is not None:
            norm_t = thinking_level.strip().lower()
            if norm_t == "med":
                norm_t = "medium"
            if norm_t not in ("low", "medium", "high", "off"):
                raise ValueError("thinking_level 仅支持 low | medium | high | off")
            updates["CAIRN_AI_THINKING_LEVEL"] = norm_t
        if updates:
            persist_env_vars(self.env_path, updates)
            return self.reload_settings()
        return self.settings

    async def build_http_sdk_config(
        self,
        *,
        allow_interactive_oauth: bool = False,
        enable_print_packages: bool = False,
    ) -> tuple[Config, HttpClient]:
        return await self._sdk_builder_fn(
            self.settings,
            use_http_pull=True,
            enable_print_packages=enable_print_packages,
            allow_interactive_oauth=allow_interactive_oauth,
        )

    async def build_ws_sdk_config(
        self,
        *,
        execution_mode: ExecutionMode,
        allow_interactive_oauth: bool = False,
    ) -> tuple[Config, HttpClient]:
        return await self._sdk_builder_fn(
            self.settings,
            use_http_pull=False,
            push_confirmed=True,
            execution_mode=execution_mode,
            allow_interactive_oauth=allow_interactive_oauth,
        )

    async def run_doctor(self, *, allow_interactive_oauth: bool = False) -> dict[str, Any]:
        """Run full Longbridge connectivity, packages, balances, and cache diagnostics."""
        if self._doctor_runner_fn is not None:
            return await self._doctor_runner_fn(allow_interactive_oauth)

        cfg, _ = await self.build_http_sdk_config(
            allow_interactive_oauth=allow_interactive_oauth,
            enable_print_packages=False,
        )
        qctx = AsyncQuoteContext.create(cfg)
        tctx = AsyncTradeContext.create(cfg)

        member_id = str(await qctx.member_id())
        quote_level = str(await qctx.quote_level())
        packages = await qctx.quote_package_details()

        balances_out: list[dict[str, Any]] = []
        balance_warning: str | None = None
        try:
            balances = await tctx.account_balance()
            for b in balances:
                balances_out.append(
                    {
                        "currency": str(b.currency),
                        "net_assets": str(b.net_assets),
                        "total_cash": str(b.total_cash),
                        "buy_power": str(b.buy_power),
                    }
                )
        except Exception as exc:
            balance_warning = f"账户资产查询跳过（可能未勾选资产权限或为美股区账户）: {exc}"

        probe_syms = ["700.HK", "AAPL.US", "600519.SH"]
        quotes = await qctx.quote(probe_syms)
        quotes_out = [
            {
                "symbol": str(q.symbol),
                "last_done": str(q.last_done),
                "volume": int(q.volume),
                "timestamp": str(q.timestamp),
            }
            for q in quotes
        ]

        used = len(self.state_db.get_month_symbols())
        disk_mb = round(self.store.disk_usage_bytes() / (1024 * 1024), 2)

        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "member_id": member_id,
            "quote_level": quote_level,
            "auth_mode": self.settings.cairn_auth_mode,
            "execution_mode": self.settings.cairn_execution_mode.value,
            "balances": balances_out,
            "balance_warning": balance_warning,
            "packages": [
                {
                    "key": str(p.key),
                    "name": str(p.name),
                    "description": str(p.description),
                }
                for p in packages
            ],
            "probe_quotes": quotes_out,
            "quota": {
                "used": used,
                "budget": self.settings.cairn_monthly_quota_budget,
            },
            "disk_usage_mb": disk_mb,
        }
