"""Unified lifecycle manager for QuoteHub (single WS), Feishu WS Bot, and test notifications."""

from __future__ import annotations

import asyncio
import json
import os
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from longbridge.openapi import AsyncQuoteContext, AsyncTradeContext
from rich.console import Console

from cairn.backtest.engine import BacktestEngine
from cairn.broker.auth import resolve_effective_quote
from cairn.core.config import load_strategies_config, load_universe
from cairn.core.errors import MonitorLockError
from cairn.core.models import (
    AdjustMode,
    ExecutionMode,
    Market,
    Period,
    Signal,
    SignalSide,
    TradeSessionFilter,
)
from cairn.data.catalog import sync_symbol_catalog
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.execution.oms import OrderManager
from cairn.execution.risk import RiskConfig, RiskManager
from cairn.live.quote_hub import QuoteHub
from cairn.notify.cards import QuoteSnapshot, build_backup_card
from cairn.notify.channel import NotificationKind, NotificationMessage
from cairn.notify.dispatcher import (
    BaseNotifier,
    ConsoleNotifier,
    FeishuWebhookNotifier,
    MacOSNotifier,
    SignalDispatcher,
)
from cairn.notify.lark_bot import (
    FeishuTarget,
    LarkAppNotifier,
    LarkCommandRouter,
    LarkWsBot,
    infer_receive_id_type,
    merge_feishu_targets,
    parse_receive_ids,
)
from cairn.notify.weixin_bot import (
    WeixinBotManager,
    WeixinNotifier,
    load_weixin_account,
    render_weixin_help_markdown,
    render_weixin_macro_markdown,
    render_weixin_ping_markdown,
    render_weixin_status_markdown,
)
from cairn.notify.slash_commands import (
    CAIRN_SLASH_COMMANDS,
    LarkSlashCommandManager,
    RemoteSlashCommand,
    SlashCommandSyncReport,
)
from cairn.service.ai_service import AiService
from cairn.service.auth_service import AuthService
from cairn.service.backup_service import BackupService
from cairn.service.watchlist_service import WatchlistService
from cairn.strategy import STRATEGY_REGISTRY, create_strategy


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _intraday_strategies_signature(
    db_strategies: list[dict[str, Any]],
) -> tuple[tuple[str, str, str, tuple[str, ...], str], ...]:
    """Canonical fingerprint of enabled intraday strategies managed by QuoteHub."""
    rows: list[tuple[str, str, str, tuple[str, ...], str]] = []
    for item in db_strategies:
        if not item.get("enabled"):
            continue
        period = str(item.get("period") or "").strip().lower()
        if not period or period == Period.DAY.value:
            continue
        syms = tuple(
            sorted({str(s).strip().upper() for s in (item.get("symbols") or []) if str(s).strip()})
        )
        if not syms:
            continue
        params_canon = json.dumps(item.get("params") or {}, sort_keys=True, ensure_ascii=False)
        rows.append((str(item["name"]), str(item["type"]).strip().lower(), period, syms, params_canon))
    rows.sort()
    return tuple(rows)


class RuntimeManager:
    """Manages QuoteHub single-WS monitor, Feishu WS bot, lock guard, and test notifications.

    Shared by both `cairn monitor`/`cairn bot`/`cairn notify-test` (CLI) and `cairn web` (FastAPI),
    enforcing the single-quote-WebSocket guardrail via `data/.monitor.lock`.
    """

    def __init__(
        self,
        *,
        auth_service: AuthService,
        state_db: StateDatabase,
        store: MarketDataStore,
        universe_path: Path | None = None,
        strategies_path: Path | None = None,
        console: Console | None = None,
        ai_service: AiService | None = None,
        watchlist_service: WatchlistService | None = None,
        backup_service: BackupService | None = None,
    ) -> None:
        self.auth_service = auth_service
        self.state_db = state_db
        self.store = store
        self.universe_path = universe_path if universe_path is not None else auth_service.settings.universe_file
        self.strategies_path = strategies_path if strategies_path is not None else auth_service.settings.strategies_file
        self.console = console or Console()
        self.ai_service = ai_service or AiService.from_auth_service(auth_service)
        self.watchlist_service = watchlist_service or WatchlistService(
            universe_path=self.universe_path,
            state_db=self.state_db,
        )
        self.backup_service = backup_service or BackupService(auth_service.settings)

        self.lock_path = self.auth_service.settings.cairn_data_dir / ".monitor.lock"
        self._lock = asyncio.Lock()

        self._hub: QuoteHub | None = None
        self._hub_task: asyncio.Task[None] | None = None
        self._ws_bot: LarkWsBot | None = None
        self.weixin_account_path = self.auth_service.settings.cairn_data_dir / "weixin_account.json"
        self.weixin_bot = WeixinBotManager(
            self.weixin_account_path,
            base_url=self.auth_service.settings.cairn_weixin_base_url,
            bot_type=self.auth_service.settings.cairn_weixin_bot_type,
            on_event=self._emit_status_event,
            text_handler=self._handle_weixin_text,
        )
        self._monitor_mode: ExecutionMode = ExecutionMode.SIGNAL_ONLY
        self._monitor_source: str | None = None
        self._monitor_started_at: datetime | None = None
        self._active_intraday_signature: tuple[tuple[str, str, str, tuple[str, ...], str], ...] = ()
        self._last_error: str | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=200)

    def _record_event(self, event: dict[str, Any]) -> None:
        self._events.appendleft(event)

    def _emit_status_event(self, kind: str, message: str, **extra: Any) -> None:
        self._record_event(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "kind": kind,
                "message": message,
                **extra,
            }
        )

    # --- Single-WebSocket Cross-Process Lock ---

    def read_external_lock(self) -> dict[str, Any] | None:
        """Inspect `data/.monitor.lock`; clean stale locks and return live external owner if any."""
        if not self.lock_path.exists():
            return None
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            pid = int(data.get("pid", 0))
        except Exception:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            return None

        if pid == os.getpid():
            return None
        if not _is_pid_alive(pid):
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            return None
        return data

    def _acquire_lock(self, source: str, mode: ExecutionMode) -> None:
        ext = self.read_external_lock()
        if ext is not None:
            raise MonitorLockError(
                f"检测到另一个 Cairn 进程（{ext.get('source', 'cli')} · PID {ext.get('pid')}）正在占用唯一行情 WebSocket，"
                f"为防止踢下线已阻止重复启动。",
                pid=int(ext.get("pid", 0)),
                source=str(ext.get("source", "cli")),
            )
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "source": source,
            "mode": mode.value,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = self.lock_path.with_suffix(".lock.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.lock_path)

    def _release_lock(self) -> None:
        if not self.lock_path.exists():
            return
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if int(data.get("pid", 0)) == os.getpid():
                self.lock_path.unlink()
        except Exception:
            pass

    # --- Shared Notifier & Dispatcher Builders ---

    @staticmethod
    def _mask_feishu_id(val: str) -> str:
        s = val.strip()
        return (s[:6] + "***" + s[-4:]) if len(s) > 10 else s

    def _resolve_feishu_targets(self) -> list[FeishuTarget]:
        s = self.auth_service.settings
        return merge_feishu_targets(
            s.cairn_feishu_receive_id,
            self.state_db.list_feishu_targets(),
            default_receive_id_type=s.cairn_feishu_receive_id_type,
        )

    def list_feishu_targets(self) -> list[dict[str, Any]]:
        targets = self._resolve_feishu_targets()
        return [
            {
                "receive_id": t.receive_id,
                "receive_id_hint": self._mask_feishu_id(t.receive_id),
                "name": t.name,
                "receive_id_type": infer_receive_id_type(t.receive_id, t.receive_id_type),
                "enabled": t.enabled,
                "strategies": list(t.strategies),
                "receive_all": t.receive_all,
                "receive_ops_alerts": t.receive_ops_alerts,
                "is_default": t.is_default,
            }
            for t in targets
        ]

    def upsert_feishu_target(
        self,
        *,
        receive_id: str,
        name: str = "",
        receive_id_type: str = "auto",
        enabled: bool = True,
        strategies: list[str] | None = None,
        receive_all: bool = False,
        receive_ops_alerts: bool = False,
    ) -> list[dict[str, Any]]:
        self.state_db.upsert_feishu_target(
            receive_id=receive_id,
            name=name,
            receive_id_type=receive_id_type,
            enabled=enabled,
            strategies=strategies,
            receive_all=receive_all,
            receive_ops_alerts=receive_ops_alerts,
        )
        self.refresh_live_dispatcher()
        return self.list_feishu_targets()

    def delete_feishu_target(self, receive_id: str) -> tuple[bool, list[dict[str, Any]]]:
        deleted = self.state_db.delete_feishu_target(receive_id)
        if deleted:
            self.refresh_live_dispatcher()
        return deleted, self.list_feishu_targets()

    async def discover_feishu_chats(self) -> list[dict[str, Any]]:
        lark_app = self.build_lark_app_notifier()
        if lark_app is None:
            raise ValueError(
                "未配置飞书自建应用凭证（CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET）。"
            )
        chats = await lark_app.list_bot_chats()
        configured_ids = {t.receive_id for t in self._resolve_feishu_targets()}
        return [
            {
                "chat_id": c["chat_id"],
                "name": c["name"],
                "chat_status": c["chat_status"],
                "already_configured": c["chat_id"] in configured_ids,
            }
            for c in chats
        ]

    def build_lark_app_notifier(self) -> LarkAppNotifier | None:
        s = self.auth_service.settings
        if s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip():
            targets = self._resolve_feishu_targets()
            return LarkAppNotifier(
                app_id=s.cairn_feishu_app_id,
                app_secret=s.cairn_feishu_app_secret,
                receive_id=s.cairn_feishu_receive_id,
                receive_id_type=s.cairn_feishu_receive_id_type,
                domain=s.cairn_feishu_domain,
                targets=targets,
            )
        return None

    def _resolve_symbol_display_name(self, symbol: str) -> str:
        try:
            return self.state_db.resolve_symbol_name(symbol)
        except Exception:
            return ""

    def build_weixin_notifier(self) -> WeixinNotifier | None:
        s = self.auth_service.settings
        if not s.cairn_weixin_enabled:
            return None
        acct = load_weixin_account(self.weixin_account_path)
        if acct.is_connected:
            return WeixinNotifier(
                self.weixin_account_path,
                symbol_name_resolver=self._resolve_symbol_display_name,
            )
        return None

    def build_lark_slash_command_manager(self) -> LarkSlashCommandManager | None:
        s = self.auth_service.settings
        if s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip():
            return LarkSlashCommandManager(
                app_id=s.cairn_feishu_app_id,
                app_secret=s.cairn_feishu_app_secret,
                domain=s.cairn_feishu_domain,
            )
        return None

    async def list_feishu_slash_commands(self) -> list[RemoteSlashCommand]:
        mgr = self.build_lark_slash_command_manager()
        if mgr is None:
            raise ValueError(
                "未配置飞书自建应用凭证（CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET）。"
            )
        return await mgr.list_commands()

    async def sync_feishu_slash_commands(
        self,
        *,
        prune: bool = False,
        dry_run: bool = False,
    ) -> SlashCommandSyncReport:
        mgr = self.build_lark_slash_command_manager()
        if mgr is None:
            raise ValueError(
                "未配置飞书自建应用凭证（CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET）。"
            )
        return await mgr.sync_commands(
            CAIRN_SLASH_COMMANDS,
            prune=prune,
            dry_run=dry_run,
        )

    def is_channel_enabled(self, channel_key: str) -> bool:
        """Resolve effective channel toggle (SQLite `channel_prefs` overrides `.env` defaults)."""
        key = channel_key.strip().lower()
        prefs = self.state_db.get_channel_prefs()
        if key in prefs:
            return bool(prefs[key])
        s = self.auth_service.settings
        if key == "console":
            return bool(s.cairn_notify_console)
        if key == "macos":
            return bool(s.cairn_notify_macos)
        if key == "weixin":
            return bool(s.cairn_weixin_enabled)
        if key == "feishu":
            return True
        return False

    def refresh_live_dispatcher(self) -> bool:
        """Hot-refresh notifiers on active QuoteHub / Feishu Bot dispatchers in-place."""
        fresh_notifiers = self.build_dispatcher().notifiers
        updated = False
        if self._hub is not None and self._hub_task is not None and not self._hub_task.done():
            self._hub.dispatcher.notifiers = list(fresh_notifiers)
            updated = True
        if self._ws_bot is not None and getattr(self._ws_bot.router, "dispatcher", None) is not None:
            self._ws_bot.router.dispatcher.notifiers = list(fresh_notifiers)
            updated = True
        return updated

    def set_channel_enabled(self, channel_key: str, enabled: bool) -> list[dict[str, Any]]:
        self.state_db.set_channel_enabled(channel_key, enabled)
        self.refresh_live_dispatcher()
        return self.list_channels_status()

    def list_channels_status(self) -> list[dict[str, Any]]:
        """Unified status view for all outbound notification channels (Feishu / Weixin / macOS)."""
        import platform as _plat

        s = self.auth_service.settings
        wx = self.weixin_bot.get_status()
        feishu_targets = self.list_feishu_targets()
        enabled_targets = [t for t in feishu_targets if t["enabled"]]
        feishu_app_creds_ok = bool(s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip())
        feishu_app_ok = bool(feishu_app_creds_ok and enabled_targets)
        feishu_webhook_ok = bool(s.cairn_feishu_webhook_url.strip())
        feishu_ready = feishu_app_ok or feishu_webhook_ok
        app_id_raw = s.cairn_feishu_app_id.strip()
        app_id_hint = self._mask_feishu_id(app_id_raw)
        recv_hints = [str(t["receive_id_hint"]) for t in enabled_targets]
        recv_hint = ", ".join(recv_hints)
        if feishu_app_ok:
            if len(enabled_targets) == 1:
                t0 = enabled_targets[0]
                t0_label = t0["name"] or t0["receive_id_hint"]
                feishu_summary = f"自建应用 {app_id_hint} · 接收目标 {t0_label}"
            else:
                labels = [str(t["name"] or t["receive_id_hint"]) for t in enabled_targets[:3]]
                extra = f" 等{len(enabled_targets)}个" if len(enabled_targets) > 3 else ""
                feishu_summary = f"自建应用 {app_id_hint} · {len(enabled_targets)} 个目标 ({'、'.join(labels)}{extra})"
        elif feishu_webhook_ok:
            feishu_summary = "自定义群 Webhook"
        elif feishu_app_creds_ok:
            feishu_summary = f"自建应用 {app_id_hint} · 未启用任何接收目标"
        else:
            feishu_summary = "未配置飞书应用凭证"

        return [
            {
                "key": "feishu",
                "label": "飞书通知",
                "enabled": self.is_channel_enabled("feishu"),
                "ready": feishu_ready,
                "render_format": "飞书 Card 2.0 交互卡片",
                "summary": feishu_summary,
                "detail": {
                    "app_configured": feishu_app_creds_ok,
                    "app_id_hint": app_id_hint,
                    "receive_id_hint": recv_hint,
                    "receive_id_hints": recv_hints,
                    "receive_count": len(enabled_targets),
                    "targets": feishu_targets,
                    "domain": s.cairn_feishu_domain,
                    "ws_running": self._ws_bot is not None,
                    "webhook_configured": feishu_webhook_ok,
                },
            },
            {
                "key": "weixin",
                "label": "微信通知",
                "enabled": self.is_channel_enabled("weixin"),
                "ready": bool(wx["connected"]),
                "render_format": "微信卡片风 Markdown",
                "summary": (
                    f"账号 {wx['user_id_hint'] or '已绑定'} · {'会话已激活' if wx['has_context_token'] else '待发消息激活'}"
                    if wx["connected"]
                    else "未扫码绑定（支持原生 iLink 扫码）"
                ),
                "detail": wx,
            },
            {
                "key": "macos",
                "label": "macOS 桌面通知",
                "enabled": self.is_channel_enabled("macos"),
                "ready": _plat.system() == "Darwin",
                "render_format": "系统原生弹窗通知",
                "summary": "本机 macOS 通知中心" if _plat.system() == "Darwin" else "仅 macOS 可用",
                "detail": {"platform": _plat.system()},
            },
        ]

    # --- Dynamic Monitor Strategies (SQLite CRUD with one-time YAML migration) ---

    def ensure_monitor_strategies_seeded(self) -> list[dict[str, Any]]:
        """Return DB strategies, automatically migrating from `strategies.yaml` + default D1 macro watch on first run."""
        existing = self.state_db.list_monitor_strategies()
        if existing:
            return existing
        seed_rows: list[dict[str, Any]] = []
        try:
            cfg = load_strategies_config(self.strategies_path)
            for item in cfg.strategies:
                seed_rows.append(
                    {
                        "name": item.name,
                        "type": item.type,
                        "enabled": item.enabled,
                        "period": item.period.value,
                        "symbols": list(item.symbols),
                        "params": dict(item.params),
                        "channels": [],
                        "buy_only": False,
                    }
                )
        except Exception:
            pass
        if not any(r["type"] == "macro_all_weather" for r in seed_rows):
            watch_syms = [
                x.strip().upper()
                for x in self.auth_service.settings.cairn_macro_watch_symbols.replace(";", ",").split(",")
                if x.strip()
            ] or ["159915.SZ"]
            seed_rows.append(
                {
                    "name": "macro_all_weather_d1",
                    "type": "macro_all_weather",
                    "enabled": True,
                    "period": "day",
                    "symbols": watch_syms,
                    "params": {},
                    "channels": [],
                    "buy_only": bool(self.auth_service.settings.cairn_macro_buy_only),
                }
            )
        self.state_db.seed_monitor_strategies_if_empty(seed_rows)
        return self.state_db.list_monitor_strategies()

    def list_monitor_strategies(self) -> list[dict[str, Any]]:
        return self.ensure_monitor_strategies_seeded()

    def upsert_monitor_strategy(
        self,
        *,
        name: str,
        strategy_type: str,
        enabled: bool = True,
        period: str = "1m",
        symbols: list[str] | None = None,
        params: dict[str, Any] | None = None,
        channels: list[str] | None = None,
        buy_only: bool = False,
        feishu_targets: list[str] | None = None,
    ) -> dict[str, Any]:
        self.ensure_monitor_strategies_seeded()
        st_type = strategy_type.strip().lower()
        if st_type not in STRATEGY_REGISTRY:
            raise ValueError(f"未知策略类型 '{strategy_type}'，可选: {', '.join(sorted(STRATEGY_REGISTRY))}")
        try:
            eff_period = Period(period.strip().lower())
        except ValueError as exc:
            raise ValueError(f"不支持的周期 '{period}'") from exc
        clean_syms: list[str] = []
        for raw_s in symbols or []:
            sym = raw_s.strip().upper()
            if not sym:
                continue
            Market.from_symbol(sym)
            clean_syms.append(sym)
        if not clean_syms:
            raise ValueError("请至少添加一个监听标的（如 159915.SZ / 700.HK / AAPL.US）")
        valid_channels = {"feishu", "weixin", "macos", "console"}
        clean_ch = [c.strip().lower() for c in (channels or []) if c.strip().lower() in valid_channels]
        saved = self.state_db.upsert_monitor_strategy(
            name=name.strip(),
            strategy_type=st_type,
            enabled=enabled,
            period=eff_period.value,
            symbols=clean_syms,
            params=params or {},
            channels=clean_ch,
            buy_only=buy_only,
        )
        if feishu_targets is not None:
            self.state_db.sync_strategy_feishu_targets(saved["name"], feishu_targets)
            self.refresh_live_dispatcher()
        return saved

    def delete_monitor_strategy(self, name: str) -> bool:
        self.ensure_monitor_strategies_seeded()
        return self.state_db.delete_monitor_strategy(name)

    def build_dispatcher(self) -> SignalDispatcher:
        s = self.auth_service.settings
        notifiers: list[BaseNotifier] = []
        if self.is_channel_enabled("console"):
            notifiers.append(ConsoleNotifier(self.console))
        if self.is_channel_enabled("macos"):
            notifiers.append(MacOSNotifier())
        if self.is_channel_enabled("feishu"):
            lark_app = self.build_lark_app_notifier()
            if lark_app is not None and any(t.enabled for t in lark_app.targets):
                notifiers.append(lark_app)
            if s.cairn_feishu_webhook_url.strip():
                notifiers.append(
                    FeishuWebhookNotifier(
                        webhook_url=s.cairn_feishu_webhook_url,
                        secret=s.cairn_feishu_secret,
                    )
                )
        if self.is_channel_enabled("weixin"):
            wx_notifier = self.build_weixin_notifier()
            if wx_notifier is not None:
                notifiers.append(wx_notifier)
        return SignalDispatcher(
            notifiers=notifiers,
            state_db=self.state_db,
            cooldown_seconds=s.cairn_signal_cooldown_seconds,
        )

    def _allowed_open_ids(self) -> set[str]:
        return {
            x.strip()
            for x in self.auth_service.settings.cairn_feishu_allowed_open_ids.split(",")
            if x.strip()
        }

    async def _make_quote_fetcher(self, *, allow_interactive_oauth: bool = False):
        cfg, _ = await self.auth_service.build_http_sdk_config(
            allow_interactive_oauth=allow_interactive_oauth
        )
        qctx = AsyncQuoteContext.create(cfg)

        async def _fetch(symbol: str) -> QuoteSnapshot | None:
            sym = symbol.upper()
            quotes = await qctx.quote([sym])
            if not quotes:
                return None
            q = quotes[0]
            ext = resolve_effective_quote(q)
            return QuoteSnapshot(
                symbol=q.symbol.upper(),
                market=Market.from_symbol(q.symbol),
                last_done=float(q.last_done),
                prev_close=float(q.prev_close),
                open=float(q.open),
                high=float(q.high),
                low=float(q.low),
                volume=int(q.volume),
                turnover=float(q.turnover),
                timestamp_str=str(q.timestamp),
                extended_price=ext["extended_price"],
                extended_prev_close=ext["extended_prev_close"],
                extended_session=ext["extended_session"],
                extended_timestamp_str=ext["extended_timestamp_str"],
            )

        return _fetch

    # --- Test Notification ---

    async def send_test_signal(
        self,
        symbol: str = "600519.SH",
        *,
        channels: list[str] | None = None,
        feishu_target: str | None = None,
    ) -> dict[str, Any]:
        sym = symbol.upper().strip() or "600519.SH"
        dispatcher = self.build_dispatcher()
        explicit_feishu_ids = parse_receive_ids(feishu_target) if feishu_target else []
        eff_channels = channels
        if explicit_feishu_ids and eff_channels is None:
            eff_channels = ["feishu"]
        # Ensure LarkAppNotifier is available even if user hasn't enabled any target yet when explicitly testing a target
        if explicit_feishu_ids and not any(isinstance(n, LarkAppNotifier) for n in dispatcher.notifiers):
            lark_app = self.build_lark_app_notifier()
            if lark_app is not None:
                dispatcher.notifiers.append(lark_app)

        sig = Signal(
            signal_id=f"test:{sym}:{int(datetime.now(timezone.utc).timestamp())}",
            strategy="cairn_self_test",
            strategy_display_name="通道联调测试",
            symbol=sym,
            market=Market.from_symbol(sym),
            period=Period.MIN_1,
            side=SignalSide.BUY,
            price=1472.36,
            timestamp=datetime.now(timezone.utc),
            reason="Cairn 多通道通知联调测试（非真实交易信号，仅验证各已启用渠道是否正常送达）",
            indicators={"ema_9": 1473.1, "ema_21": 1470.5, "vol_ratio": 1.45},
        )
        msg_meta: dict[str, Any] = {}
        if explicit_feishu_ids:
            msg_meta["feishu_target_ids"] = explicit_feishu_ids
        msg = NotificationMessage.from_signal(
            sig,
            kind=NotificationKind.TEST,
            symbol_name=self._resolve_symbol_display_name(sym),
            target_channels=eff_channels,
            metadata=msg_meta,
        )
        outcomes = await dispatcher.dispatch_message(msg, force=True)
        feishu_error: str | None = None
        feishu_targets: dict[str, bool] | None = None
        weixin_error: str | None = None
        for n in dispatcher.notifiers:
            if isinstance(n, LarkAppNotifier):
                if n.last_error:
                    feishu_error = n.last_error
                if n.last_results:
                    feishu_targets = dict(n.last_results)
            if isinstance(n, WeixinNotifier) and n.last_error:
                weixin_error = n.last_error
        self._emit_status_event("system", f"已发送通道联调测试 ({sym})，回执: {outcomes}")
        return {
            "signal_id": sig.signal_id,
            "kind": NotificationKind.TEST.value,
            "symbol": sym,
            "outcomes": outcomes,
            "feishu_error": feishu_error,
            "feishu_targets": feishu_targets,
            "weixin_error": weixin_error,
        }

    # --- Feishu Bot CLI-Aligned Runners ---

    async def _run_feishu_doctor(self) -> dict[str, Any]:
        return await self.auth_service.run_doctor(allow_interactive_oauth=False)

    async def _run_feishu_sync(
        self,
        *,
        symbols: list[str] | None = None,
        period: str = "1m",
        days: int = 15,
    ) -> dict[str, Any]:
        eff_period = Period(period)
        target_list: list[tuple[str, TradeSessionFilter]] = []
        if symbols:
            for s in symbols:
                clean = s.strip().upper()
                if clean:
                    target_list.append((clean, TradeSessionFilter.INTRADAY))
        else:
            uni = load_universe(self.universe_path)
            for sym, _, sym_sess, _ in uni.all_symbols():
                target_list.append((sym, sym_sess))

        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=max(1, days))

        cfg, http_cli = await self.auth_service.build_http_sdk_config(
            allow_interactive_oauth=False
        )
        qctx = AsyncQuoteContext.create(cfg)
        syncer = HistorySyncer(
            quote_ctx=qctx,
            store=self.store,
            state_db=self.state_db,
            quota_budget=self.auth_service.settings.cairn_monthly_quota_budget,
            http_client=http_cli,
        )
        sym_only = [sym for sym, _ in target_list]
        if sym_only:
            try:
                await syncer.sync_static_info(sym_only)
            except Exception:
                pass

        rows: list[dict[str, Any]] = []
        for sym, sym_sess in target_list:
            try:
                rep = await syncer.sync_symbol(
                    symbol=sym,
                    period=eff_period,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    session=sym_sess,
                )
                await syncer.sync_corp_actions(sym)
                rows.append(
                    {
                        "symbol": rep.symbol,
                        "cache_hit_only": rep.cache_hit_only,
                        "fetched_bars": rep.fetched_bars,
                        "total_cached_bars": rep.total_cached_bars,
                        "api_calls": rep.api_calls,
                        "new_quota_consumed": rep.new_quota_consumed,
                        "note": rep.note,
                    }
                )
            except QuotaBudgetExceededError as exc:
                rows.append({"symbol": sym, "error": f"配额中止: {exc}"})
                break
            except Exception as exc:
                rows.append({"symbol": sym, "error": str(exc).replace("\n", " ")[:100]})

        return {
            "period": eff_period.value,
            "days": days,
            "span_label": f"{start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')} (HTTP 拉取，不占 WS)",
            "results": rows,
        }

    async def _run_feishu_backtest(
        self,
        *,
        symbols: list[str],
        strategy: str = "ema_cross",
        period: str = "1m",
        days: int = 15,
    ) -> dict[str, Any]:
        eff_period = Period(period)
        if strategy not in STRATEGY_REGISTRY:
            raise ValueError(
                f"未知策略 '{strategy}'，可选：{', '.join(sorted(STRATEGY_REGISTRY))}"
            )

        def _execute() -> dict[str, Any]:
            end_dt = datetime.now(timezone.utc)
            start_dt = end_dt - timedelta(days=max(1, days))
            results: list[dict[str, Any]] = []
            missing: list[str] = []
            for raw_sym in symbols:
                sym = raw_sym.strip().upper()
                if not sym:
                    continue
                bars = self.store.load_bars(
                    sym,
                    eff_period,
                    start=start_dt,
                    end=end_dt,
                    session=TradeSessionFilter.INTRADAY,
                    adjust=AdjustMode.FORWARD,
                )
                if not bars:
                    missing.append(sym)
                    continue
                st = self.state_db.get_static(sym)
                lot_size = st.lot_size if st else None
                strat_obj = create_strategy(strategy, name=strategy)
                engine = BacktestEngine(
                    initial_capital=100_000.0,
                    slippage_bps=2.0,
                    lot_size=lot_size,
                )
                res = engine.run(sym, eff_period, bars, strat_obj)
                results.append(
                    {
                        "symbol": res.symbol,
                        "market": res.market.value,
                        "bars_count": res.bars_count,
                        "total_return_pct": res.total_return_pct,
                        "buy_hold_return_pct": res.buy_hold_return_pct,
                        "sharpe_ratio": res.sharpe_ratio,
                        "max_drawdown_pct": res.max_drawdown_pct,
                        "win_rate_pct": res.win_rate_pct,
                        "closed_round_trips": res.closed_round_trips,
                        "total_fees": res.total_fees,
                    }
                )
            return {
                "strategy": strategy,
                "period": eff_period.value,
                "days": days,
                "results": results,
                "missing_symbols": missing,
            }

        return await asyncio.to_thread(_execute)

    async def _run_feishu_catalog_sync(self, *, markets: str = "CN,HK,US") -> dict[str, Any]:
        mkt_tuple = tuple(m.strip().upper() for m in markets.split(",") if m.strip()) or ("CN", "HK", "US")
        res = await sync_symbol_catalog(
            self.state_db,
            markets=mkt_tuple,
            universe_path=self.universe_path,
        )
        return {
            "total_catalog_size": res.total_catalog_size,
            "by_market": dict(res.by_market),
            "warnings": list(res.warnings),
        }

    # --- Feishu WS Bot Lifecycle ---

    async def start_feishu_bot(
        self,
        *,
        dispatcher: SignalDispatcher | None = None,
        execution_mode: ExecutionMode | None = None,
        allow_interactive_oauth: bool = False,
        sync_slash_commands: bool | None = None,
    ) -> dict[str, Any]:
        if self._ws_bot is not None:
            return self.get_status()

        s = self.auth_service.settings
        lark_app = self.build_lark_app_notifier()
        if lark_app is None:
            raise ValueError(
                "未配置飞书自建应用凭证（CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET）。"
            )

        disp = dispatcher or self.build_dispatcher()
        quote_fetcher = None
        try:
            quote_fetcher = await self._make_quote_fetcher(
                allow_interactive_oauth=allow_interactive_oauth
            )
        except Exception:
            quote_fetcher = None

        main_loop = asyncio.get_running_loop()

        def _trigger_backup_from_feishu(source: str = "feishu") -> dict[str, Any]:
            def _on_done(res: dict[str, Any]) -> None:
                ok = bool(res.get("ok"))
                dur = res.get("duration_seconds")
                notice = (
                    f"✓ 云端增量备份完成（耗时 {dur}s）"
                    if ok
                    else f"✗ 云端增量备份失败：{res.get('error', '未知错误')}"
                )
                self._emit_status_event("system" if ok else "error", f"[Google Drive] {notice}")
                fresh_lark = self.build_lark_app_notifier() or lark_app
                if any(t.enabled and t.receive_ops_alerts for t in fresh_lark.targets) and main_loop.is_running():
                    card = build_backup_card(
                        self.backup_service.get_status(include_remote=False),
                        notice=notice,
                    )
                    try:
                        asyncio.run_coroutine_threadsafe(
                            fresh_lark.send_card(card, ops_alert=True),
                            main_loop,
                        )
                    except Exception:
                        pass

            return self.backup_service.start_backup_background(
                source=source,
                on_complete=_on_done,
            )

        router = LarkCommandRouter(
            state_db=self.state_db,
            store=self.store,
            quota_budget=s.cairn_monthly_quota_budget,
            execution_mode=(execution_mode or self._monitor_mode).value,
            dispatcher=disp,
            allowed_open_ids=self._allowed_open_ids(),
            quote_fetcher=quote_fetcher,
            status_provider=lambda: {
                "subscribed_count": len(self._hub._collect_subscriptions()) if self._hub else 0,
                "bars_received": self._hub.bars_received if self._hub else 0,
            },
            ai_status_provider=self.ai_service.get_status,
            ai_config_updater=self.ai_service.update_config,
            watchlist_provider=self.watchlist_service.list_watchlist,
            watchlist_adder=self.watchlist_service.add_symbol,
            watchlist_remover=self.watchlist_service.remove_symbol,
            doctor_runner=self._run_feishu_doctor,
            sync_runner=self._run_feishu_sync,
            backtest_runner=self._run_feishu_backtest,
            catalog_syncer=self._run_feishu_catalog_sync,
            notify_tester=self.send_test_signal,
            available_strategies=sorted(STRATEGY_REGISTRY),
            backup_status_provider=self.backup_service.get_status,
            backup_runner=_trigger_backup_from_feishu,
            backup_scheduler=self.backup_service.configure_schedule,
        )
        ws_bot = LarkWsBot(
            app_id=s.cairn_feishu_app_id,
            app_secret=s.cairn_feishu_app_secret,
            notifier=lark_app,
            router=router,
            domain=s.cairn_feishu_domain,
            main_loop=main_loop,
            console=self.console,
        )
        ws_bot.start_in_background()
        self._ws_bot = ws_bot
        self._emit_status_event("system", "飞书 WebSocket 长连接机器人已启动")

        should_sync = (
            s.cairn_feishu_auto_sync_commands
            if sync_slash_commands is None
            else sync_slash_commands
        )
        if should_sync:
            try:
                sync_rep = await self.sync_feishu_slash_commands(prune=False)
                if sync_rep.created or sync_rep.updated:
                    msg = (
                        f"飞书斜杠命令（/）已自动同步：新增 {len(sync_rep.created)} / "
                        f"更新 {len(sync_rep.updated)} / 保持 {len(sync_rep.unchanged)}"
                    )
                    self.console.print(f"[green]✓ {msg}[/green]")
                    self._emit_status_event("system", msg)
                if sync_rep.errors:
                    err_summary = "; ".join(f"/{k}: {v}" for k, v in list(sync_rep.errors.items())[:3])
                    self.console.print(f"[yellow]⚠ 部分飞书斜杠命令同步失败: {err_summary}[/yellow]")
            except Exception as exc:
                self.console.print(f"[yellow]⚠ 飞书斜杠命令自动同步跳过: {exc}[/yellow]")

        return self.get_status()

    async def stop_feishu_bot(self) -> dict[str, Any]:
        if self._ws_bot is not None:
            self._ws_bot.stop()
            self._ws_bot = None
            self._emit_status_event("system", "飞书 WebSocket 长连接机器人已停止")
        return self.get_status()

    # --- QuoteHub Single-WS Monitor Lifecycle ---

    async def _start_monitor_unlocked(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.SIGNAL_ONLY,
        start_feishu_ws: bool = True,
        source: str = "web",
        allow_interactive_oauth: bool = False,
        duration_seconds: float | None = None,
    ) -> dict[str, Any]:
        if self._hub_task is not None and not self._hub_task.done():
            return self.get_status()

        self._acquire_lock(source=source, mode=mode)
        try:
            uni = load_universe(self.universe_path)
            db_strategies = self.list_monitor_strategies()
            symbol_sessions = {sym: sess for sym, _, sess, _ in uni.all_symbols()}
            # QuoteHub streams intraday bars; D1 macro strategies are evaluated post-close by MacroSignalService
            active_strategies = [
                (
                    create_strategy(item["type"], name=item["name"], params=item["params"]),
                    Period(item["period"]),
                    item["symbols"],
                )
                for item in db_strategies
                if item["enabled"] and item["period"] != Period.DAY.value and item["symbols"]
            ]
            if not active_strategies:
                raise ValueError("数据库中没有处于启用状态的盘中监控策略（1m/5m/15m/1h）。")
            intraday_sig = _intraday_strategies_signature(db_strategies)

            cfg, _ = await self.auth_service.build_ws_sdk_config(
                execution_mode=mode,
                allow_interactive_oauth=allow_interactive_oauth,
            )

            s = self.auth_service.settings
            risk_cfg = RiskConfig(max_overnight_order_notional=s.cairn_us_overnight_max_notional)
            if mode == ExecutionMode.PAPER and not s.cairn_legacy_strategies_broker_exec:
                # Isolate legacy monitor_strategies to local SQLite shadow ledger only (zero broker orders)
                order_mgr = OrderManager(
                    mode=ExecutionMode.PAPER,
                    risk_manager=RiskManager(risk_cfg),
                    state_db=self.state_db,
                    trade_ctx=None,
                    shadow_only=True,
                    us_outside_rth=s.cairn_us_outside_rth,
                )
            elif mode != ExecutionMode.SIGNAL_ONLY:
                qctx_check = AsyncQuoteContext.create(cfg)
                actual_member = str(await qctx_check.member_id())
                if mode == ExecutionMode.LIVE and actual_member != s.cairn_confirm_member_id.strip():
                    raise RuntimeError(
                        f"安全拦截：当前登录 Member ID ({actual_member}) 与 CAIRN_CONFIRM_MEMBER_ID "
                        f"({s.cairn_confirm_member_id}) 不一致，拒绝进入 LIVE 模式！"
                    )
                tctx = AsyncTradeContext.create(cfg, loop_=asyncio.get_running_loop())
                order_mgr = OrderManager(
                    mode=mode,
                    risk_manager=RiskManager(risk_cfg),
                    state_db=self.state_db,
                    trade_ctx=tctx,
                    us_outside_rth=s.cairn_us_outside_rth,
                )
                if mode == ExecutionMode.PAPER:
                    await order_mgr.verify_paper_channel()
                await order_mgr.start_trade_push()
            else:
                order_mgr = OrderManager(
                    mode=ExecutionMode.SIGNAL_ONLY,
                    risk_manager=RiskManager(risk_cfg),
                    state_db=self.state_db,
                    us_outside_rth=s.cairn_us_outside_rth,
                )

            dispatcher = self.build_dispatcher()
            hub = QuoteHub(
                sdk_config=cfg,
                store=self.store,
                dispatcher=dispatcher,
                strategies=active_strategies,
                symbol_sessions=symbol_sessions,
                order_manager=order_mgr,
                warmup_bars=uni.defaults.warmup_bars,
                console=self.console,
                on_event=self._record_event,
                managed_by_db=True,
            )
            # Inject pluggable AI evaluator into live StrategyContext if active provider is configured
            if self.ai_service.get_status()["configured"]:
                hub.ctx.state["ai_evaluator"] = self.ai_service
            self._hub = hub
            self._monitor_mode = mode
            self._monitor_source = source
            self._monitor_started_at = datetime.now(timezone.utc)
            self._active_intraday_signature = intraday_sig
            self._last_error = None

            if start_feishu_ws and s.cairn_feishu_ws_enabled and self.build_lark_app_notifier() is not None:
                try:
                    await self.start_feishu_bot(
                        dispatcher=dispatcher,
                        execution_mode=mode,
                        allow_interactive_oauth=allow_interactive_oauth,
                    )
                except Exception as exc:
                    self._emit_status_event("warning", f"飞书 WS 联动启动跳过: {exc}")

            async def _run_hub() -> None:
                self._emit_status_event(
                    "system",
                    f"QuoteHub 实时监控已启动（模式={mode.value}，来源={source}，订阅={len(hub._collect_subscriptions())} 路）",
                )
                try:
                    await hub.run(duration_seconds=duration_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_error = str(exc)
                    self._emit_status_event("error", f"QuoteHub 异常退出：{exc}")
                finally:
                    if self._hub is hub:
                        self._release_lock()
                    self._emit_status_event(
                        "system",
                        f"QuoteHub 实时监控已停止（累计接收 Confirmed Bar: {hub.bars_received}）",
                    )

            self._hub_task = asyncio.create_task(_run_hub(), name="cairn-quotehub-monitor")
        except Exception:
            self._release_lock()
            raise

        return self.get_status()

    async def _stop_monitor_unlocked(self, *, stop_feishu_ws: bool = True) -> dict[str, Any]:
        if self._hub is not None:
            self._hub.stop()
        if self._hub_task is not None and not self._hub_task.done():
            try:
                await asyncio.wait_for(self._hub_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._hub_task.cancel()
                try:
                    await self._hub_task
                except BaseException:
                    pass
        self._hub_task = None
        self._active_intraday_signature = ()
        self._release_lock()
        if stop_feishu_ws:
            await self.stop_feishu_bot()
        return self.get_status()

    async def start_monitor(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.SIGNAL_ONLY,
        start_feishu_ws: bool = True,
        source: str = "web",
        allow_interactive_oauth: bool = False,
        duration_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Start the single-WS QuoteHub monitor in a managed background task."""
        async with self._lock:
            return await self._start_monitor_unlocked(
                mode=mode,
                start_feishu_ws=start_feishu_ws,
                source=source,
                allow_interactive_oauth=allow_interactive_oauth,
                duration_seconds=duration_seconds,
            )

    async def wait_monitor(self) -> None:
        """Await the active QuoteHub background task (used by CLI foreground `cairn monitor`)."""
        task = self._hub_task
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def stop_monitor(self, *, stop_feishu_ws: bool = True) -> dict[str, Any]:
        async with self._lock:
            return await self._stop_monitor_unlocked(stop_feishu_ws=stop_feishu_ws)

    async def sync_monitor_if_running(self) -> dict[str, Any]:
        """Hot-sync a running QuoteHub with latest SQLite `monitor_strategies`.

        - If monitor is stopped: no-op (`action="none"`).
        - If active intraday strategy signature is unchanged (e.g. D1-only or channel/buy_only edit):
          no WS reconnect (`action="unchanged"`).
        - If no enabled intraday strategies remain: auto-stop QuoteHub while keeping bots alive (`action="stopped"`).
        - Otherwise: reload QuoteHub cleanly in-place with updated strategies/symbols/params (`action="reloaded"`).
        """
        async with self._lock:
            if self._hub_task is None or self._hub_task.done():
                return {"action": "none", "monitor_running": False}

            db_strategies = self.list_monitor_strategies()
            new_sig = _intraday_strategies_signature(db_strategies)
            if new_sig == self._active_intraday_signature:
                return {"action": "unchanged", "monitor_running": True}

            if not new_sig:
                await self._stop_monitor_unlocked(stop_feishu_ws=False)
                self._emit_status_event(
                    "system",
                    "所有盘中监控策略已停用，QuoteHub 实时监控已自动停止（飞书/微信机器人保持运行）",
                )
                return {"action": "stopped", "monitor_running": False}

            prev_mode = self._monitor_mode
            prev_source = self._monitor_source or "web"
            await self._stop_monitor_unlocked(stop_feishu_ws=False)
            try:
                await self._start_monitor_unlocked(
                    mode=prev_mode,
                    start_feishu_ws=False,
                    source=prev_source,
                    allow_interactive_oauth=False,
                )
                self._emit_status_event(
                    "system",
                    "盘中监控策略配置已变更，QuoteHub 实时监控已自动热重载",
                )
                return {"action": "reloaded", "monitor_running": True}
            except Exception as exc:
                self._last_error = f"策略热重载失败：{exc}"
                self._emit_status_event(
                    "warning",
                    f"盘中监控策略变更后热重载失败（已安全停止旧监控）：{exc}",
                )
                return {"action": "reload_failed", "monitor_running": False, "error": str(exc)}

    async def _handle_weixin_text(self, _user_id: str, text: str) -> str | None:
        cmd = text.strip()
        low = cmd.lower()
        if low in ("/help", "help", "帮助"):
            return render_weixin_help_markdown()
        if low in ("/ping", "ping", "hi", "hello", "测试", "绑定"):
            return render_weixin_ping_markdown()
        if low in ("/status", "status", "状态"):
            from cairn.service.macro_signal_service import SUPPORTED_DAILY_MACRO_STRATEGIES

            st = self.get_status()
            macro_strats = [
                x
                for x in self.list_monitor_strategies()
                if x["enabled"] and str(x.get("type") or "").lower() in SUPPORTED_DAILY_MACRO_STRATEGIES
            ]
            watch_syms = list(
                dict.fromkeys(sym for ms in macro_strats for sym in ms["symbols"])
            ) or [
                x.strip().upper()
                for x in self.auth_service.settings.cairn_macro_watch_symbols.split(",")
                if x.strip()
            ]
            watch_labels = [
                f"`{sym}` {self._resolve_symbol_display_name(sym)}".strip() for sym in watch_syms
            ]
            buy_only_flag = (
                all(ms["buy_only"] for ms in macro_strats)
                if macro_strats
                else bool(self.auth_service.settings.cairn_macro_buy_only)
            )
            return render_weixin_status_markdown(
                monitor_running=bool(st["monitor_running"]),
                feishu_ws_running=bool(st["feishu_ws_running"]),
                watch_labels=watch_labels,
                buy_only=buy_only_flag,
            )
        if low.startswith("/macro") or low in ("宏观", "创业板", "黄金", "信号"):
            from cairn.data.tushare import MacroDataStore
            from cairn.service.macro_signal_service import (
                SUPPORTED_DAILY_MACRO_STRATEGIES,
                evaluate_macro_strategy_symbol,
                parse_watch_symbols,
            )

            macro_strats = [
                x
                for x in self.list_monitor_strategies()
                if x["enabled"] and str(x.get("type") or "").lower() in SUPPORTED_DAILY_MACRO_STRATEGIES
            ]
            macro_store = MacroDataStore(self.store.data_dir, market_store=self.store)
            jobs: list[tuple[str, str, dict[str, Any]]] = []
            if macro_strats:
                seen_pairs: set[tuple[str, str]] = set()
                for ms in macro_strats:
                    stype = str(ms["type"]).lower()
                    params = dict(ms.get("params") or {})
                    for sym in ms["symbols"]:
                        clean = str(sym).strip().upper()
                        if clean and (stype, clean) not in seen_pairs:
                            seen_pairs.add((stype, clean))
                            jobs.append((stype, clean, params))
            else:
                for sym in parse_watch_symbols(self.auth_service.settings.cairn_macro_watch_symbols):
                    jobs.append(("macro_all_weather", sym, {}))

            bundles: dict[str, dict[str, Any]] = {}
            items: list[dict[str, Any]] = []
            for stype, sym, params in jobs[:6]:
                if stype not in bundles:
                    if stype == "macro_all_weather":
                        bundles[stype] = await asyncio.to_thread(macro_store.get_macro_all_weather_bundle)
                    elif stype == "etf_flow_regime":
                        bundles[stype] = await asyncio.to_thread(macro_store.get_csi300_ratio_series_map)
                    elif stype == "us_macro_all_weather":
                        bundles[stype] = await asyncio.to_thread(macro_store.get_us_macro_bundle)
                    elif stype == "gold_macro_all_weather":
                        bundles[stype] = await asyncio.to_thread(macro_store.get_gold_macro_bundle)
                ev = await asyncio.to_thread(
                    evaluate_macro_strategy_symbol,
                    strategy_type=stype,
                    symbol=sym,
                    store=self.store,
                    macro_bundle=bundles.get(stype) or {},
                    macro_store=macro_store,
                    params=params,
                )
                ev["symbol_name"] = self._resolve_symbol_display_name(sym)
                items.append(ev)
            return render_weixin_macro_markdown(items)
        return None

    async def start_weixin_bot(self) -> dict[str, Any]:
        """Start native Weixin iLink long-poll listener if account is bound."""
        s = self.auth_service.settings
        if not s.cairn_weixin_enabled:
            return self.weixin_bot.get_status()
        return await self.weixin_bot.start_polling(text_handler=self._handle_weixin_text)

    async def stop_weixin_bot(self) -> None:
        await self.weixin_bot.stop_polling()

    async def shutdown(self) -> None:
        """Gracefully stop all background services on process exit."""
        await self.stop_monitor(stop_feishu_ws=True)
        await self.stop_weixin_bot()

    def get_status(self) -> dict[str, Any]:
        running = self._hub_task is not None and not self._hub_task.done()
        ext = self.read_external_lock()
        uptime_sec = (
            round((datetime.now(timezone.utc) - self._monitor_started_at).total_seconds(), 1)
            if running and self._monitor_started_at
            else 0.0
        )
        wx_st = self.weixin_bot.get_status()
        return {
            "monitor_running": running,
            "source": self._monitor_source if running else None,
            "pid": os.getpid() if running else None,
            "mode": self._monitor_mode.value if running else self.auth_service.settings.cairn_execution_mode.value,
            "started_at": self._monitor_started_at.isoformat() if running and self._monitor_started_at else None,
            "uptime_seconds": uptime_sec,
            "subscribed_count": len(self._hub._collect_subscriptions()) if running and self._hub else 0,
            "bars_received": self._hub.bars_received if self._hub else 0,
            "feishu_ws_running": self._ws_bot is not None,
            "weixin_connected": wx_st["connected"],
            "weixin_polling": wx_st["polling"],
            "external_monitor": ext,
            "last_error": self._last_error,
            "recent_events": list(self._events)[:80],
        }
