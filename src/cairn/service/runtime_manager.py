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
from cairn.execution.risk import RiskManager
from cairn.live.quote_hub import QuoteHub
from cairn.notify.cards import QuoteSnapshot, build_backup_card
from cairn.notify.dispatcher import (
    BaseNotifier,
    ConsoleNotifier,
    FeishuWebhookNotifier,
    MacOSNotifier,
    SignalDispatcher,
)
from cairn.notify.lark_bot import LarkAppNotifier, LarkCommandRouter, LarkWsBot
from cairn.notify.weixin_bot import WeixinBotManager, WeixinNotifier, format_weight_bar, load_weixin_account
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

    def build_lark_app_notifier(self) -> LarkAppNotifier | None:
        s = self.auth_service.settings
        if s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip():
            return LarkAppNotifier(
                app_id=s.cairn_feishu_app_id,
                app_secret=s.cairn_feishu_app_secret,
                receive_id=s.cairn_feishu_receive_id,
                receive_id_type=s.cairn_feishu_receive_id_type,
                domain=s.cairn_feishu_domain,
            )
        return None

    def _resolve_symbol_display_name(self, symbol: str) -> str:
        sym = symbol.upper().strip()
        try:
            names = self.state_db.get_catalog_names([sym])
            if names.get(sym):
                return names[sym]
            st = self.state_db.get_static(sym)
            if st and (st.name_zh or st.name_en):
                return st.name_zh or st.name_en
        except Exception:
            pass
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

    def build_dispatcher(self) -> SignalDispatcher:
        s = self.auth_service.settings
        notifiers: list[BaseNotifier] = []
        if s.cairn_notify_console:
            notifiers.append(ConsoleNotifier(self.console))
        if s.cairn_notify_macos:
            notifiers.append(MacOSNotifier())
        lark_app = self.build_lark_app_notifier()
        if lark_app is not None and s.cairn_feishu_receive_id.strip():
            notifiers.append(lark_app)
        if s.cairn_feishu_webhook_url.strip():
            notifiers.append(
                FeishuWebhookNotifier(
                    webhook_url=s.cairn_feishu_webhook_url,
                    secret=s.cairn_feishu_secret,
                )
            )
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
            )

        return _fetch

    # --- Test Notification ---

    async def send_test_signal(self, symbol: str = "600519.SH") -> dict[str, Any]:
        sym = symbol.upper().strip() or "600519.SH"
        dispatcher = self.build_dispatcher()
        sig = Signal(
            signal_id=f"test:{sym}:{int(datetime.now(timezone.utc).timestamp())}",
            strategy="cairn_self_test",
            symbol=sym,
            market=Market.from_symbol(sym),
            period=Period.MIN_1,
            side=SignalSide.BUY,
            price=1472.36,
            timestamp=datetime.now(timezone.utc),
            reason="Cairn 信号推送通道联调测试（飞书自建应用 + 终端 + macOS 通知）",
            indicators={"ema_9": 1473.1, "ema_21": 1470.5, "vol_ratio": 1.45},
        )
        outcomes = await dispatcher.dispatch(sig, force=True)
        feishu_error: str | None = None
        weixin_error: str | None = None
        for n in dispatcher.notifiers:
            if isinstance(n, LarkAppNotifier) and n.last_error:
                feishu_error = n.last_error
            if isinstance(n, WeixinNotifier) and n.last_error:
                weixin_error = n.last_error
        self._emit_status_event("system", f"已发送测试通知 ({sym})，回执: {outcomes}")
        return {
            "signal_id": sig.signal_id,
            "symbol": sym,
            "outcomes": outcomes,
            "feishu_error": feishu_error,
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
                if lark_app.receive_id and main_loop.is_running():
                    card = build_backup_card(
                        self.backup_service.get_status(include_remote=False),
                        notice=notice,
                    )
                    try:
                        asyncio.run_coroutine_threadsafe(lark_app.send_card(card), main_loop)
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
            if self._hub_task is not None and not self._hub_task.done():
                return self.get_status()

            self._acquire_lock(source=source, mode=mode)
            try:
                uni = load_universe(self.universe_path)
                strat_cfg = load_strategies_config(self.strategies_path)
                symbol_sessions = {sym: sess for sym, _, sess, _ in uni.all_symbols()}
                active_strategies = [
                    (create_strategy(item.type, name=item.name, params=item.params), item.period, item.symbols)
                    for item in strat_cfg.strategies
                    if item.enabled
                ]
                if not active_strategies:
                    raise ValueError("config/strategies.yaml 中没有处于启用状态的策略。")

                cfg, _ = await self.auth_service.build_ws_sdk_config(
                    execution_mode=mode,
                    allow_interactive_oauth=allow_interactive_oauth,
                )

                s = self.auth_service.settings
                if mode != ExecutionMode.SIGNAL_ONLY:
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
                        risk_manager=RiskManager(),
                        state_db=self.state_db,
                        trade_ctx=tctx,
                    )
                    await order_mgr.start_trade_push()
                else:
                    order_mgr = OrderManager(
                        mode=ExecutionMode.SIGNAL_ONLY,
                        risk_manager=RiskManager(),
                        state_db=self.state_db,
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
                )
                # Inject pluggable AI evaluator into live StrategyContext if active provider is configured
                if self.ai_service.get_status()["configured"]:
                    hub.ctx.state["ai_evaluator"] = self.ai_service
                self._hub = hub
                self._monitor_mode = mode
                self._monitor_source = source
                self._monitor_started_at = datetime.now(timezone.utc)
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
            self._release_lock()
            if stop_feishu_ws:
                await self.stop_feishu_bot()
        return self.get_status()

    async def _handle_weixin_text(self, _user_id: str, text: str) -> str | None:
        cmd = text.strip()
        low = cmd.lower()
        if low in ("/help", "help", "帮助"):
            return (
                "### 🧭 Cairn 叠石量化 · 微信助手\n\n"
                "| 指令 | 说明 |\n"
                "| :--- | :--- |\n"
                "| `/macro` | 查看五维宏观全天候最新仓位与 5 盏灯状态 |\n"
                "| `/status` | 查看监控、飞书/微信通道与监听标的 |\n"
                "| `/ping` | 测试微信通道连通性 |\n\n"
                "> 💡 每次发消息都会自动刷新推送会话上下文。"
            )
        if low in ("/ping", "ping", "hi", "hello", "测试", "绑定"):
            return (
                "### ✅ Cairn 微信通道已连通\n\n"
                "> 盘后五维宏观信号与实盘买卖提醒将同步推送到此微信。\n\n"
                "- 发送 `/macro` 查看创业板最新五维打分\n"
                "- 发送 `/status` 查看系统运行状态"
            )
        if low in ("/status", "status", "状态"):
            st = self.get_status()
            watch_syms = [
                x.strip().upper()
                for x in self.auth_service.settings.cairn_macro_watch_symbols.split(",")
                if x.strip()
            ]
            watch_labels = [
                f"`{sym}` {self._resolve_symbol_display_name(sym)}".strip() for sym in watch_syms
            ]
            return (
                "### ⚙️ Cairn 叠石量化 · 运行状态\n\n"
                "| 模块 | 状态 |\n"
                "| :--- | :--- |\n"
                f"| 实时监控 | {'🟢 运行中' if st['monitor_running'] else '⚪ 未启动'} |\n"
                f"| 飞书长连接 | {'🟢 在线' if st['feishu_ws_running'] else '⚪ 离线'} |\n"
                "| 微信通道 | 🟢 在线（长轮询） |\n"
                f"| 宏观监听 | {', '.join(watch_labels) or '`159915.SZ`'} |\n"
                f"| 推送过滤 | {'仅买入/加仓' if self.auth_service.settings.cairn_macro_buy_only else '买卖变动均推送'} |\n\n"
                "---\n"
                "发送 `/macro` 查看最新五维宏观全天候打分"
            )
        if low.startswith("/macro") or low in ("宏观", "创业板", "信号"):
            from cairn.data.tushare import MacroDataStore
            from cairn.service.macro_signal_service import (
                evaluate_macro_all_weather_symbol,
                parse_watch_symbols,
            )

            syms = parse_watch_symbols(self.auth_service.settings.cairn_macro_watch_symbols)
            macro_store = MacroDataStore(self.store.data_dir)
            bundle = await asyncio.to_thread(macro_store.get_macro_all_weather_bundle)
            blocks = ["### 📊 五维宏观全天候 · D1 盘后状态"]
            for sym in syms[:5]:
                ev = await asyncio.to_thread(
                    evaluate_macro_all_weather_symbol,
                    symbol=sym,
                    store=self.store,
                    macro_bundle=bundle,
                )
                sym_name = self._resolve_symbol_display_name(sym)
                title = f"`{sym}` {sym_name}".strip()
                if not ev.get("ok"):
                    blocks.append(f"- {title}：⚠️ {ev.get('error')}")
                    continue
                w_pct = float(ev["target_weight_pct"])
                ind = ev.get("indicators") or {}
                ls = ev.get("last_signal") or {}
                today_badge = "🔥 **今日触发新信号（建议明早开盘操作）**" if ev["triggered_today"] else "今日仓位无变动"
                card_lines = [
                    "",
                    f"#### {title}",
                    f"> {today_badge}",
                    "",
                    "| 项目 | 数值 |",
                    "| :--- | :--- |",
                    f"| 最新收盘 | `{ev['latest_date']}` · **`{ev['latest_close']:.4f}`** |",
                    f"| 目标仓位 | {format_weight_bar(w_pct)} **`{w_pct:.0f}%`** |",
                ]
                if "ERP_PCT" in ind:
                    card_lines.append(f"| 股债性价比 ERP | `{ind['ERP_PCT']:.2f}%` |")
                if "M1_ACCEL_3M" in ind:
                    card_lines.append(f"| M1 3个月加速 | `{ind['M1_ACCEL_3M']:+.2f}%` |")
                if "CREDIT_IMPULSE" in ind:
                    card_lines.append(f"| 社融信用脉冲 | `{ind['CREDIT_IMPULSE']:+.2f}%` |")
                if "CPI_PPI_SCISSORS" in ind:
                    card_lines.append(f"| CPI-PPI 剪刀差 | `{ind['CPI_PPI_SCISSORS']:+.2f}%` |")
                if "SMA_60" in ind:
                    card_lines.append(f"| 60日均线 SMA60 | `{ind['SMA_60']:.4f}` |")
                if ls:
                    side_icon = "🟢 BUY" if ls.get("side") == "BUY" else "🔴 SELL"
                    card_lines.append("")
                    card_lines.append(
                        f"**最近信号**：`{ls.get('date')}` {side_icon} @`{ls.get('price')}`\n"
                        f"- {ls.get('reason')}"
                    )
                blocks.append("\n".join(card_lines))
            blocks.append("\n---\n📅 工作日 15:35 自动盘后巡检 · 变动时双推飞书 + 微信")
            return "\n".join(blocks)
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
