"""Unified operational reliability service: 15-retry Longbridge-first daily sync, alerting, and launchd schedules.

Design principles:
- Longbridge-first daily incremental sync (`1m` + `day` + `static_info` + `corp_actions`) so Cairn
  continues seamlessly without depending on Tushare after Tushare expires.
- Bounded exponential-backoff retries (default `max_retries=15`) for transient network/rate-limit
  glitches, with immediate fast-fail on non-retryable auth/quota errors.
- Persists every job run and every exhausted/critical failure into isolated `cairn_ops.sqlite`.
- Dispatches Feishu Card 2.0 (OpenAPI or Webhook) + macOS system alert when failures persist
  after exhausting retries.
- Manages macOS `launchd` recurring schedules (`daily-sync-apac`, `daily-sync-us`, `catalog-sync`).
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

import httpx
from longbridge.openapi import OpenApiException
from rich.console import Console

from cairn.core.config import CairnSettings, load_universe
from cairn.core.errors import AuthRequiredError
from cairn.core.models import MARKET_TIMEZONES, Market, Period, TradeSessionFilter
from cairn.data.integrity import BarGap
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import TushareAuthError
from cairn.notify.cards import build_ops_alert_card
from cairn.notify.dispatcher import compute_feishu_sign
from cairn.notify.lark_bot import LarkAppNotifier, merge_feishu_targets
from cairn.service.auth_service import AuthService
from cairn.service.data_sync_service import (
    DataSource,
    DataSyncService,
    resolve_background_sync_targets,
    resolve_day_only_cn_targets,
)

T = TypeVar("T")

DEFAULT_LAUNCHD_PATH = (
    "{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
)

DAILY_APAC_LABEL = "com.cairn.daily-sync-apac"
DAILY_US_LABEL = "com.cairn.daily-sync-us"
DAILY_GAP_CHECK_LABEL = "com.cairn.daily-gap-check"
CATALOG_SYNC_LABEL = "com.cairn.catalog-sync"

# Auth/permission/quota OpenAPI error codes that should never burn 15 retries
_NON_RETRYABLE_OPENAPI_CODES: frozenset[int] = frozenset({401, 403, 301001, 301002, 301003, 301607})

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_cmd_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _resolve_cairn_program_args() -> list[str]:
    cairn_bin = shutil.which("cairn")
    if cairn_bin and Path(cairn_bin).is_file():
        return [str(Path(cairn_bin).resolve())]
    home_local = Path.home() / ".local" / "bin" / "cairn"
    if home_local.is_file():
        return [str(home_local.resolve())]
    return [sys.executable, "-m", "cairn.cli.main"]


class RetryExhaustedError(RuntimeError):
    """Raised when an operation still fails after exhausting all retry attempts."""

    def __init__(
        self,
        *,
        attempts: int,
        retries_used: int,
        last_error: Exception,
        non_retryable: bool = False,
    ) -> None:
        self.attempts = attempts
        self.retries_used = retries_used
        self.last_error = last_error
        self.non_retryable = non_retryable
        tag = "不可重试错误" if non_retryable else f"重试 {retries_used} 次后仍失败"
        super().__init__(f"{tag} ({type(last_error).__name__}): {last_error}")


def is_non_retryable_error(exc: Exception) -> bool:
    """Return True for permanent auth/quota/validation errors where retrying 15x is pointless."""
    if isinstance(
        exc,
        (QuotaBudgetExceededError, AuthRequiredError, TushareAuthError, ValueError, PermissionError),
    ):
        return True
    if isinstance(exc, OpenApiException):
        code = getattr(exc, "code", None)
        if code in _NON_RETRYABLE_OPENAPI_CODES:
            return True
    msg = str(exc).lower()
    if (
        "301607" in msg
        or "unauthorized" in msg
        or "invalid token" in msg
        or "token expired" in msg
        or "鉴权失败" in msg
        or "token已失效" in msg
        or "token无效" in msg
        or "token过期" in msg
    ):
        return True
    return False


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 15,
    base_delay: float = 2.0,
    max_delay: float = 30.0,
    backoff_factor: float = 1.5,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    on_retry: Callable[[int, Exception, float], None] | None = None,
) -> tuple[T, int]:
    """Execute async callable `fn`, retrying transient failures up to `max_retries` times.

    Returns `(result, retries_used)`. Raises `RetryExhaustedError` on permanent failure or
    exhaustion.
    """
    eff_max = max(0, int(max_retries))
    attempt = 0
    while True:
        attempt += 1
        try:
            result = await fn()
            return result, attempt - 1
        except Exception as exc:
            if is_non_retryable_error(exc):
                raise RetryExhaustedError(
                    attempts=attempt,
                    retries_used=attempt - 1,
                    last_error=exc,
                    non_retryable=True,
                ) from exc
            if attempt > eff_max:
                raise RetryExhaustedError(
                    attempts=attempt,
                    retries_used=eff_max,
                    last_error=exc,
                    non_retryable=False,
                ) from exc
            delay = min(base_delay * (backoff_factor ** (attempt - 1)), max_delay)
            if on_retry is not None:
                try:
                    on_retry(attempt, exc, delay)
                except Exception:
                    pass
            if delay > 0:
                await sleep_fn(delay)


class OpsService:
    """Orchestrates resilient daily syncs, failure persistence in `cairn_ops.sqlite`, alerts, and launchd."""

    def __init__(
        self,
        *,
        settings: CairnSettings,
        auth_service: AuthService,
        state_db: StateDatabase,
        store: MarketDataStore,
        ops_db: OpsLogDatabase | None = None,
        data_sync_service: DataSyncService | None = None,
        console: Console | None = None,
        lark_notifier: LarkAppNotifier | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        command_runner: CommandRunner | None = None,
        launchagents_dir: Path | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.settings = settings
        self.auth_service = auth_service
        self.state_db = state_db
        self.store = store
        self.ops_db = ops_db or OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
        self.data_sync_service = data_sync_service or DataSyncService(
            auth_service=auth_service,
            state_db=state_db,
            store=store,
            ops_db=self.ops_db,
            universe_path=settings.universe_file,
        )
        self.console = console or Console()
        self._explicit_lark_notifier = lark_notifier
        self._sleep_fn = sleep_fn
        self._runner: CommandRunner = command_runner or _default_cmd_runner
        self._launchagents_dir = (
            launchagents_dir
            if launchagents_dir is not None
            else (Path.home() / "Library" / "LaunchAgents")
        )
        self._platform = platform_name or sys.platform

    def _build_lark_notifier(self) -> LarkAppNotifier | None:
        if self._explicit_lark_notifier is not None:
            return self._explicit_lark_notifier
        s = self.settings
        if not (s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip()):
            return None
        targets = merge_feishu_targets(
            s.cairn_feishu_receive_id,
            self.state_db.list_feishu_targets(),
            default_receive_id_type=s.cairn_feishu_receive_id_type,
        )
        if any(t.enabled and t.receive_ops_alerts for t in targets):
            return LarkAppNotifier(
                app_id=s.cairn_feishu_app_id,
                app_secret=s.cairn_feishu_app_secret,
                receive_id=s.cairn_feishu_receive_id,
                receive_id_type=s.cairn_feishu_receive_id_type,
                domain=s.cairn_feishu_domain,
                targets=targets,
            )
        return None

    async def send_ops_alert(
        self,
        *,
        title: str,
        job_name: str,
        summary: str,
        failed_items: list[dict[str, Any]] | None = None,
        total_items: int = 0,
        failed_count: int = 0,
        max_retries: int = 15,
        retries_total: int = 0,
        duration_seconds: float = 0.0,
        trigger_source: str = "launchd",
        severity: str = "error",
    ) -> dict[str, bool]:
        """Dispatch an operational alert via Feishu Card 2.0 (app or webhook) + macOS notification."""
        card = build_ops_alert_card(
            title=title,
            job_name=job_name,
            summary=summary,
            failed_items=failed_items,
            total_items=total_items,
            failed_count=failed_count,
            max_retries=max_retries,
            retries_total=retries_total,
            duration_seconds=duration_seconds,
            trigger_source=trigger_source,
            ops_db_path=str(self.ops_db.db_path),
            severity=severity,
        )
        outcomes: dict[str, bool] = {}

        # 1. Feishu Self-Built App OpenAPI (preferred; routed only to ops_alert-enabled targets)
        lark_notifier = self._build_lark_notifier()
        if lark_notifier is not None:
            try:
                if self._explicit_lark_notifier is not None:
                    ok = await lark_notifier.send_card(card)
                else:
                    ok = await lark_notifier.send_card(card, ops_alert=True)
                outcomes["feishu_app"] = bool(ok)
                if not ok:
                    self.ops_db.safe_record_api_error(
                        source="ops_alert",
                        endpoint="feishu_app:send_card",
                        error_type="FeishuAlertFailed",
                        message=lark_notifier.last_error or "Feishu OpenAPI send_card returned False",
                        context={"job_name": job_name, "title": title},
                    )
            except Exception as exc:
                outcomes["feishu_app"] = False
                self.ops_db.safe_record_api_error(
                    source="ops_alert",
                    endpoint="feishu_app:send_card",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    context={"job_name": job_name, "title": title},
                )

        # 2. Fallback to Feishu custom group webhook if configured and app notifier wasn't used/succeeded
        webhook_url = self.settings.cairn_feishu_webhook_url.strip()
        if webhook_url and not outcomes.get("feishu_app"):
            try:
                payload: dict[str, Any] = {"msg_type": "interactive", "card": card}
                secret = self.settings.cairn_feishu_secret.strip()
                if secret:
                    ts = int(time.time())
                    payload["timestamp"] = str(ts)
                    payload["sign"] = compute_feishu_sign(secret, ts)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(webhook_url, json=payload)
                    ok = resp.status_code == 200 and resp.json().get("code", 0) == 0
                outcomes["feishu_webhook"] = bool(ok)
            except Exception as exc:
                outcomes["feishu_webhook"] = False
                self.ops_db.safe_record_api_error(
                    source="ops_alert",
                    endpoint="feishu_webhook",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    context={"job_name": job_name, "title": title},
                )

        # 3. macOS desktop notification (respecting channel_prefs)
        prefs = self.state_db.get_channel_prefs()
        macos_enabled = prefs.get("macos", bool(self.settings.cairn_notify_macos))
        if macos_enabled and platform.system() == "Darwin":
            try:
                clean_title = title.replace('"', '\\"')
                clean_sub = f"任务: {job_name} ({trigger_source})".replace('"', '\\"')
                clean_msg = summary.replace('"', '\\"').replace("\n", " ")[:180]
                script = (
                    f'display notification "{clean_msg}" with title "{clean_title}" '
                    f'subtitle "{clean_sub}" sound name "Basso"'
                )
                await asyncio.to_thread(
                    subprocess.run,
                    ["osascript", "-e", script],
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
                outcomes["macos"] = True
            except Exception:
                outcomes["macos"] = False

        # 4. Native Weixin iLink Channel (when bound and enabled in channel_prefs)
        wx_enabled = prefs.get("weixin", bool(self.settings.cairn_weixin_enabled))
        wx_path = self.settings.cairn_data_dir / "weixin_account.json"
        if wx_enabled:
            from cairn.notify.channel import NotificationMessage
            from cairn.notify.weixin_bot import WeixinNotifier, load_weixin_account

            if load_weixin_account(wx_path).is_connected:
                wx_notifier = WeixinNotifier(wx_path)
                alert_fields = [
                    ("任务", f"`{job_name}` ({trigger_source})"),
                    ("失败项", f"`{failed_count}` / `{total_items}`"),
                    ("累计重试", f"`{retries_total}` 次"),
                ]
                if failed_items:
                    sample_err = "; ".join(
                        f"{it.get('target', '?')}: {str(it.get('error', ''))[:60]}"
                        for it in failed_items[:3]
                    )
                    alert_fields.append(("明细", sample_err))
                alert_msg = NotificationMessage.alert(
                    title=title,
                    summary=summary,
                    fields=alert_fields,
                    severity=severity,
                )
                try:
                    outcomes["weixin"] = await wx_notifier.send_message(alert_msg)
                except Exception:
                    outcomes["weixin"] = False

        return outcomes

    async def run_daily_sync(
        self,
        *,
        markets: set[Market] | None = None,
        periods: tuple[Period, ...] = (Period.MIN_1, Period.DAY),
        days_intraday: int = 5,
        days_daily: int = 15,
        source: DataSource = DataSource.LONGBRIDGE,
        max_retries: int = 15,
        base_delay: float = 2.0,
        max_delay: float = 30.0,
        tail_recovery_attempts: int = 3,
        trigger_source: str = "cli",
        alert_on_failure: bool = True,
        symbols: list[str] | None = None,
        universe_path: Path | None = None,
        job_name: str | None = None,
        sync_macro: bool = True,
    ) -> dict[str, Any]:
        """Run Longbridge-first incremental daily sync with up to `max_retries` retries and ops alerting."""
        eff_uni = universe_path or self.settings.universe_file
        target_list = resolve_background_sync_targets(
            self.state_db,
            eff_uni,
            markets=markets,
            symbols=symbols,
        )

        # Also refresh day-only CN symbols (e.g. Tushare-synced cross-asset ETFs) via Tushare
        # with zero Longbridge quota consumption whenever CN daily sync runs.
        day_only_cn_list: list[str] = []
        if (
            not symbols
            and Period.DAY in periods
            and (markets is None or Market.CN in markets)
            and bool(getattr(self.data_sync_service, "is_tushare_configured", False))
        ):
            day_only_cn_list = resolve_day_only_cn_targets(
                self.state_db,
                exclude_symbols={s for s, _, _ in target_list},
            )

        mkt_tag = (
            ",".join(sorted(m.value for m in markets))
            if markets
            else "ALL"
        )
        eff_job = job_name or f"daily_sync:{mkt_tag.lower()}"
        total_tasks = len(target_list) * len(periods) + len(day_only_cn_list)
        t0 = time.monotonic()

        run_id = self.ops_db.start_job_run(
            job_name=eff_job,
            trigger_source=trigger_source,
            total_items=total_tasks,
            meta={
                "markets": mkt_tag,
                "periods": [p.value for p in periods],
                "source": source.value,
                "max_retries": max_retries,
                "symbol_count": len(target_list),
                "day_only_tushare_count": len(day_only_cn_list),
            },
        )

        failed_items: list[dict[str, Any]] = []
        succeeded = 0
        cache_hits = 0
        fetched_bars_total = 0
        api_calls_total = 0
        retries_total = 0
        tail_recovered = 0
        static_info_tail_recovered = False
        aborted_reason = ""
        alert_sent = False
        eff_tail_attempts = max(0, int(tail_recovery_attempts)) if max_retries > 0 else 0
        tail_max_retries = min(max_retries, max(0, eff_tail_attempts - 1))

        now_utc = datetime.now(timezone.utc)
        deferred_static_error: RetryExhaustedError | None = None

        async def _sync_static() -> None:
            lb = await self.data_sync_service.get_longbridge_syncer(
                allow_interactive_oauth=(trigger_source == "cli")
            )
            await lb.sync_static_info([s for s, _, _ in target_list])

        # 1) Best-effort batch static_info sync (retried) when using Longbridge
        if target_list and source != DataSource.TUSHARE:
            try:
                _, r_static = await retry_async(
                    _sync_static,
                    max_retries=min(max_retries, 5),
                    base_delay=base_delay,
                    max_delay=max_delay,
                    sleep_fn=self._sleep_fn,
                )
                retries_total += r_static
            except RetryExhaustedError as exc:
                err_msg = str(exc.last_error)
                if isinstance(exc.last_error, AuthRequiredError):
                    self.ops_db.safe_record_api_error(
                        source="ops_sync",
                        endpoint="longbridge:static_info",
                        error_type=type(exc.last_error).__name__,
                        message=err_msg,
                        context={
                            "job_name": eff_job,
                            "run_id": run_id,
                            "attempts": exc.attempts,
                            "retries_used": exc.retries_used,
                            "non_retryable": exc.non_retryable,
                        },
                    )
                    aborted_reason = err_msg
                    failed_items.append(
                        {
                            "target": "longbridge:auth",
                            "attempts": exc.attempts,
                            "error": err_msg,
                        }
                    )
                elif not exc.non_retryable and eff_tail_attempts > 0:
                    deferred_static_error = exc
                else:
                    self.ops_db.safe_record_api_error(
                        source="ops_sync",
                        endpoint="longbridge:static_info",
                        error_type=type(exc.last_error).__name__,
                        message=err_msg,
                        context={
                            "job_name": eff_job,
                            "run_id": run_id,
                            "attempts": exc.attempts,
                            "retries_used": exc.retries_used,
                            "non_retryable": exc.non_retryable,
                        },
                    )

        # 2) Sync each symbol × period with up to `max_retries` retries
        deferred_tasks: list[dict[str, Any]] = []
        succeeded_after_failure = False

        def _record_stage2_failure(
            *,
            idx: int,
            sym: str,
            period: Period,
            err: Exception,
            attempts: int,
            retries_used: int,
            non_retryable: bool,
            item_ms: float,
            tail_recovery_attempted: bool,
        ) -> None:
            err_msg = str(err)
            self.ops_db.safe_record_api_error(
                source="ops_sync",
                endpoint=f"{sym}:{period.value}",
                error_type=type(err).__name__,
                message=err_msg,
                duration_ms=item_ms,
                context={
                    "job_name": eff_job,
                    "run_id": run_id,
                    "symbol": sym,
                    "period": period.value,
                    "provider": source.value,
                    "attempts": attempts,
                    "retries_used": retries_used,
                    "max_retries": max_retries,
                    "non_retryable": non_retryable,
                    "tail_recovery_attempted": tail_recovery_attempted,
                    "trigger": trigger_source,
                },
            )
            failed_items.append(
                {
                    "target": f"{sym} ({period.value})",
                    "symbol": sym,
                    "period": period.value,
                    "attempts": attempts,
                    "retries_used": retries_used,
                    "error": err_msg,
                }
            )
            self.console.print(
                f"[bold red]✗ [{idx}/{len(target_list)}] {sym} ({period.value}) "
                f"{'不可重试中止' if non_retryable else f'重试 {retries_used} 次后仍失败'}: "
                f"{err_msg[:140]}[/bold red]"
            )

        if not aborted_reason:
            for idx, (sym, _mkt, sym_sess) in enumerate(target_list, 1):
                if aborted_reason:
                    break
                for p_idx, period in enumerate(periods):
                    lookback = days_intraday if period.is_intraday else days_daily
                    start_dt = now_utc - timedelta(days=lookback)
                    # Only fetch corp_actions once per symbol (on first period)
                    sync_meta = p_idx == 0

                    async def _do_sync(
                        _sym: str = sym,
                        _period: Period = period,
                        _sess: TradeSessionFilter = sym_sess,
                        _start: datetime = start_dt,
                        _sync_meta: bool = sync_meta,
                    ):
                        return await self.data_sync_service.sync_symbol(
                            symbol=_sym,
                            period=_period,
                            session=_sess,
                            start_dt=_start,
                            end_dt=now_utc,
                            source=source,
                            allow_interactive_oauth=(trigger_source == "cli"),
                            sync_metadata=_sync_meta,
                        )

                    def _log_retry(
                        attempt_num: int,
                        err: Exception,
                        wait_s: float,
                        _sym: str = sym,
                        _period: Period = period,
                    ) -> None:
                        if attempt_num in (1, 5, 10, max_retries):
                            self.console.print(
                                f"[yellow]↻ {_sym} ({_period.value}) 第 {attempt_num}/{max_retries} 次重试"
                                f"（等待 {wait_s:.1f}s）: {str(err)[:100]}[/yellow]"
                            )

                    t_item = time.monotonic()
                    try:
                        rep, r_used = await retry_async(
                            _do_sync,
                            max_retries=max_retries,
                            base_delay=base_delay,
                            max_delay=max_delay,
                            sleep_fn=self._sleep_fn,
                            on_retry=_log_retry,
                        )
                        succeeded += 1
                        if deferred_tasks:
                            succeeded_after_failure = True
                        retries_total += r_used
                        if rep.cache_hit_only:
                            cache_hits += 1
                        fetched_bars_total += int(rep.fetched_bars)
                        api_calls_total += int(rep.api_calls)
                        if idx % 25 == 0 or idx == len(target_list) or r_used > 0:
                            retry_note = f" · 重试 {r_used} 次恢复" if r_used else ""
                            self.console.print(
                                f"[dim][{idx}/{len(target_list)}][/dim] [cyan]{sym}[/cyan] ({period.value}) "
                                f"[{rep.source}] + {rep.fetched_bars:,} bars{retry_note}"
                            )
                    except RetryExhaustedError as exc:
                        item_ms = (time.monotonic() - t_item) * 1000.0
                        is_abort = isinstance(
                            exc.last_error,
                            (QuotaBudgetExceededError, AuthRequiredError, TushareAuthError),
                        )
                        if exc.non_retryable or is_abort or eff_tail_attempts <= 0:
                            retries_total += exc.retries_used
                            _record_stage2_failure(
                                idx=idx,
                                sym=sym,
                                period=period,
                                err=exc.last_error,
                                attempts=exc.attempts,
                                retries_used=exc.retries_used,
                                non_retryable=exc.non_retryable,
                                item_ms=item_ms,
                                tail_recovery_attempted=False,
                            )
                            if is_abort:
                                aborted_reason = str(exc.last_error)
                                break
                        else:
                            deferred_tasks.append(
                                {
                                    "idx": idx,
                                    "sym": sym,
                                    "period": period,
                                    "coro_fn": _do_sync,
                                    "exc": exc,
                                    "item_ms": item_ms,
                                }
                            )
                            self.console.print(
                                f"[yellow]⏳ [{idx}/{len(target_list)}] {sym} ({period.value}) "
                                f"主轮重试 {exc.retries_used} 次后暂挂，待链路恢复后尾轮补拉: "
                                f"{str(exc.last_error)[:120]}[/yellow]"
                            )

        # 2.5) End-of-run tail recovery pass when transient early outage cleared mid-run
        if deferred_static_error is not None:
            if not aborted_reason and succeeded > 0 and eff_tail_attempts > 0:
                try:
                    _, r_tail_static = await retry_async(
                        _sync_static,
                        max_retries=tail_max_retries,
                        base_delay=base_delay,
                        max_delay=max_delay,
                        sleep_fn=self._sleep_fn,
                    )
                    retries_total += deferred_static_error.retries_used + 1 + r_tail_static
                    static_info_tail_recovered = True
                    self.console.print("[green]✓ 尾轮补拉恢复: longbridge:static_info[/green]")
                except RetryExhaustedError as exc2:
                    self.ops_db.safe_record_api_error(
                        source="ops_sync",
                        endpoint="longbridge:static_info",
                        error_type=type(exc2.last_error).__name__,
                        message=str(exc2.last_error),
                        context={
                            "job_name": eff_job,
                            "run_id": run_id,
                            "attempts": deferred_static_error.attempts + exc2.attempts,
                            "retries_used": deferred_static_error.retries_used + exc2.attempts,
                            "non_retryable": exc2.non_retryable,
                            "tail_recovery_attempted": True,
                        },
                    )
            else:
                self.ops_db.safe_record_api_error(
                    source="ops_sync",
                    endpoint="longbridge:static_info",
                    error_type=type(deferred_static_error.last_error).__name__,
                    message=str(deferred_static_error.last_error),
                    context={
                        "job_name": eff_job,
                        "run_id": run_id,
                        "attempts": deferred_static_error.attempts,
                        "retries_used": deferred_static_error.retries_used,
                        "non_retryable": deferred_static_error.non_retryable,
                        "tail_recovery_attempted": False,
                    },
                )

        if deferred_tasks:
            can_tail_recover = (
                not aborted_reason
                and succeeded_after_failure
                and eff_tail_attempts > 0
            )
            if can_tail_recover:
                self.console.print(
                    f"[cyan]↻ 链路已恢复，开始尾轮补拉 {len(deferred_tasks)} 项暂挂任务...[/cyan]"
                )
                for task in deferred_tasks:
                    orig_exc: RetryExhaustedError = task["exc"]
                    if aborted_reason:
                        retries_total += orig_exc.retries_used
                        _record_stage2_failure(
                            idx=task["idx"],
                            sym=task["sym"],
                            period=task["period"],
                            err=orig_exc.last_error,
                            attempts=orig_exc.attempts,
                            retries_used=orig_exc.retries_used,
                            non_retryable=orig_exc.non_retryable,
                            item_ms=task["item_ms"],
                            tail_recovery_attempted=False,
                        )
                        continue

                    t_tail = time.monotonic()
                    try:
                        rep, r_tail = await retry_async(
                            task["coro_fn"],
                            max_retries=tail_max_retries,
                            base_delay=base_delay,
                            max_delay=max_delay,
                            sleep_fn=self._sleep_fn,
                        )
                        succeeded += 1
                        tail_recovered += 1
                        retries_total += orig_exc.retries_used + 1 + r_tail
                        if rep.cache_hit_only:
                            cache_hits += 1
                        fetched_bars_total += int(rep.fetched_bars)
                        api_calls_total += int(rep.api_calls)
                        self.console.print(
                            f"[green]✓ 尾轮补拉恢复: {task['sym']} ({task['period'].value}) "
                            f"[{rep.source}] + {rep.fetched_bars:,} bars[/green]"
                        )
                    except RetryExhaustedError as exc2:
                        tail_ms = (time.monotonic() - t_tail) * 1000.0
                        total_attempts = orig_exc.attempts + exc2.attempts
                        total_retries = orig_exc.retries_used + exc2.attempts
                        retries_total += total_retries
                        _record_stage2_failure(
                            idx=task["idx"],
                            sym=task["sym"],
                            period=task["period"],
                            err=exc2.last_error,
                            attempts=total_attempts,
                            retries_used=total_retries,
                            non_retryable=exc2.non_retryable,
                            item_ms=task["item_ms"] + tail_ms,
                            tail_recovery_attempted=True,
                        )
                        if isinstance(
                            exc2.last_error,
                            (QuotaBudgetExceededError, AuthRequiredError, TushareAuthError),
                        ):
                            aborted_reason = str(exc2.last_error)
            else:
                for task in deferred_tasks:
                    orig_exc = task["exc"]
                    retries_total += orig_exc.retries_used
                    _record_stage2_failure(
                        idx=task["idx"],
                        sym=task["sym"],
                        period=task["period"],
                        err=orig_exc.last_error,
                        attempts=orig_exc.attempts,
                        retries_used=orig_exc.retries_used,
                        non_retryable=orig_exc.non_retryable,
                        item_ms=task["item_ms"],
                        tail_recovery_attempted=False,
                    )

        # 3) Best-effort refresh of day-only CN symbols (Tushare, 0 Longbridge quota)
        tushare_auth_failed = False
        tushare_skipped = 0
        if not aborted_reason and day_only_cn_list:
            start_day_dt = now_utc - timedelta(days=days_daily)
            for d_idx, sym in enumerate(day_only_cn_list, 1):
                async def _do_ts_day(_sym: str = sym) -> Any:
                    return await self.data_sync_service.sync_symbol(
                        symbol=_sym,
                        period=Period.DAY,
                        session=TradeSessionFilter.INTRADAY,
                        start_dt=start_day_dt,
                        end_dt=now_utc,
                        source=DataSource.TUSHARE,
                        allow_interactive_oauth=False,
                        sync_metadata=True,
                    )

                t_item = time.monotonic()
                try:
                    rep, r_used = await retry_async(
                        _do_ts_day,
                        max_retries=min(max_retries, 5),
                        base_delay=base_delay,
                        max_delay=max_delay,
                        sleep_fn=self._sleep_fn,
                    )
                    succeeded += 1
                    retries_total += r_used
                    if rep.cache_hit_only:
                        cache_hits += 1
                    fetched_bars_total += int(rep.fetched_bars)
                    api_calls_total += int(rep.api_calls)
                    if d_idx == len(day_only_cn_list) or r_used > 0:
                        self.console.print(
                            f"[dim][day-only {d_idx}/{len(day_only_cn_list)}][/dim] [cyan]{sym}[/cyan] (day) "
                            f"[{rep.source}] + {rep.fetched_bars:,} bars"
                        )
                except RetryExhaustedError as exc:
                    item_ms = (time.monotonic() - t_item) * 1000.0
                    retries_total += exc.retries_used
                    err_msg = str(exc.last_error)
                    is_ts_auth = isinstance(exc.last_error, TushareAuthError)
                    skipped_remaining = (len(day_only_cn_list) - d_idx) if is_ts_auth else 0
                    self.ops_db.safe_record_api_error(
                        source="ops_sync",
                        endpoint=f"{sym}:day:tushare",
                        error_type=type(exc.last_error).__name__,
                        message=err_msg,
                        duration_ms=item_ms,
                        context={
                            "job_name": eff_job,
                            "run_id": run_id,
                            "symbol": sym,
                            "period": "day",
                            "provider": "tushare",
                            "attempts": exc.attempts,
                            "retries_used": exc.retries_used,
                            "non_retryable": exc.non_retryable,
                            **({"aborted_remaining": skipped_remaining} if is_ts_auth else {}),
                            "trigger": trigger_source,
                        },
                    )
                    failed_items.append(
                        {
                            "target": (
                                f"tushare:auth (跳过其余 {skipped_remaining} 只仅日线 A 股)"
                                if is_ts_auth and skipped_remaining > 0
                                else f"{sym} (day · tushare)"
                            ),
                            "symbol": sym,
                            "period": "day",
                            "attempts": exc.attempts,
                            "retries_used": exc.retries_used,
                            "error": err_msg,
                        }
                    )
                    if is_ts_auth:
                        tushare_auth_failed = True
                        tushare_skipped = skipped_remaining
                        self.console.print(
                            f"[bold yellow]⚠ Tushare 鉴权失败，已终止仅日线 A 股刷新"
                            f"（跳过其余 {skipped_remaining} 只；如需静默请在 ~/.cairn/.env 设置 "
                            f"TUSHARE_ENABLED=false 或更新 TUSHARE_TOKEN）: {err_msg[:140]}[/bold yellow]"
                        )
                        break

        # 4) Incremental macro/research archive refresh (CN/US) so macro dashboards & D1 strategies never go stale
        macro_refresh_result: dict[str, Any] | None = None
        refresh_macro_fn = getattr(self.data_sync_service, "refresh_macro_datasets", None)
        if not aborted_reason and sync_macro and not symbols and callable(refresh_macro_fn):
            macro_scopes: set[str] = set()
            if markets is None or Market.CN in markets:
                macro_scopes.add("cn")
            if markets is None or Market.US in markets:
                macro_scopes.add("us")
            if macro_scopes:
                try:
                    macro_kwargs: dict[str, Any] = {
                        "scopes": macro_scopes,
                        "lookback_days": max(days_daily, 20),
                        "include_daily_basic": ("cn" in macro_scopes),
                        "include_free": True,
                    }
                    if tushare_auth_failed:
                        macro_kwargs["include_tushare"] = False
                    macro_refresh_result = await refresh_macro_fn(**macro_kwargs)
                    m_errs = (macro_refresh_result or {}).get("errors") or {}
                    for err_k, err_v in m_errs.items():
                        self.ops_db.safe_record_api_error(
                            source="ops_macro",
                            endpoint=str(err_k),
                            error_type="MacroRefreshError",
                            message=str(err_v),
                            context={"job_name": eff_job, "run_id": run_id, "trigger": trigger_source},
                        )
                    upd_tbls = int((macro_refresh_result or {}).get("updated_tables", 0))
                    self.console.print(
                        f"[dim][macro][/dim] 宏观/ETF/因子增量刷新完成 ({','.join(sorted(macro_scopes))}) · "
                        f"更新 {upd_tbls} 张表 · 告警 {len(m_errs)} 项"
                    )
                except Exception as exc:
                    macro_refresh_result = {"scopes": sorted(macro_scopes), "errors": {"fatal": str(exc)}}
                    self.ops_db.safe_record_api_error(
                        source="ops_macro",
                        endpoint="macro:refresh",
                        error_type=type(exc).__name__,
                        message=str(exc),
                        context={"job_name": eff_job, "run_id": run_id, "trigger": trigger_source},
                    )

        duration = round(time.monotonic() - t0, 2)
        self.ops_db.prune_old_errors()

        macro_note = ""
        if macro_refresh_result is not None:
            upd_tbls = int(macro_refresh_result.get("updated_tables", 0))
            m_err_cnt = len(macro_refresh_result.get("errors") or {})
            macro_note = f" · 宏观更新 {upd_tbls} 表" + (f"（{m_err_cnt} 告警）" if m_err_cnt else "")

        tail_note = f" · 尾轮恢复 {tail_recovered} 项" if tail_recovered > 0 else ""
        if not failed_items:
            status = "ok"
            summary = (
                f"完成 {succeeded}/{total_tasks} 项（缓存命中 {cache_hits} · "
                f"新增 {fetched_bars_total:,} bars · API {api_calls_total} · 重试恢复 {retries_total} 次{tail_note}{macro_note}）"
            )
        elif succeeded > 0:
            status = "partial_failed"
            skip_note = f"，因 Tushare 鉴权失败跳过其余 {tushare_skipped} 项" if tushare_skipped > 0 else ""
            summary = (
                f"部分失败：成功 {succeeded}/{total_tasks}，失败 {len(failed_items)} 项{skip_note}"
                f"（最多重试 {max_retries} 次，累计重试 {retries_total} 次{tail_note}{macro_note}）"
            )
        else:
            status = "failed"
            summary = (
                f"任务失败：0/{total_tasks} 成功，失败 {len(failed_items)} 项"
                + (f"（{aborted_reason[:120]}）" if aborted_reason else "")
            )

        if failed_items and alert_on_failure:
            outcomes = await self.send_ops_alert(
                title=f"Cairn 数据同步告警 · {eff_job}",
                job_name=eff_job,
                summary=summary,
                failed_items=failed_items,
                total_items=total_tasks,
                failed_count=len(failed_items),
                max_retries=max_retries,
                retries_total=retries_total,
                duration_seconds=duration,
                trigger_source=trigger_source,
                severity="error",
            )
            alert_sent = any(outcomes.values())

        self.ops_db.finish_job_run(
            run_id,
            status=status,
            total_items=total_tasks,
            succeeded_items=succeeded,
            failed_items=len(failed_items),
            retries_total=retries_total,
            alert_sent=alert_sent,
            summary=summary,
            error_message=aborted_reason or (failed_items[0]["error"] if failed_items else ""),
            duration_seconds=duration,
            meta={
                "markets": mkt_tag,
                "periods": [p.value for p in periods],
                "source": source.value,
                "max_retries": max_retries,
                "cache_hits": cache_hits,
                "fetched_bars": fetched_bars_total,
                "api_calls": api_calls_total,
                "macro_updated_tables": int((macro_refresh_result or {}).get("updated_tables", 0)),
                "macro_errors": len((macro_refresh_result or {}).get("errors") or {}),
                "tushare_auth_aborted": tushare_auth_failed,
                "tushare_skipped_count": tushare_skipped,
                "tail_recovered": tail_recovered,
                "static_info_tail_recovered": static_info_tail_recovered,
            },
        )

        return {
            "run_id": run_id,
            "job_name": eff_job,
            "status": status,
            "ok": status == "ok",
            "total_items": total_tasks,
            "succeeded_items": succeeded,
            "failed_items": failed_items,
            "failed_count": len(failed_items),
            "cache_hits": cache_hits,
            "fetched_bars": fetched_bars_total,
            "api_calls": api_calls_total,
            "retries_total": retries_total,
            "tail_recovered": tail_recovered,
            "static_info_tail_recovered": static_info_tail_recovered,
            "alert_sent": alert_sent,
            "duration_seconds": duration,
            "summary": summary,
            "macro_refresh": macro_refresh_result,
        }

    async def run_macro_sync(
        self,
        *,
        scopes: set[str] | None = None,
        lookback_days: int = 20,
        include_daily_basic: bool = True,
        sync_csi300_bars: bool = False,
        trigger_source: str = "cli",
        alert_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Run standalone incremental macro/ETF/factor refresh and persist run log in `cairn_ops.sqlite`."""
        eff_scopes = {s.strip().lower() for s in (scopes or {"cn", "us"}) if s and s.strip()} or {"cn", "us"}
        job_name = f"macro_sync:{','.join(sorted(eff_scopes))}"
        t0 = time.monotonic()
        run_id = self.ops_db.start_job_run(
            job_name=job_name,
            trigger_source=trigger_source,
            total_items=len(eff_scopes),
            meta={"scopes": sorted(eff_scopes), "lookback_days": lookback_days},
        )
        try:
            res = await self.data_sync_service.refresh_macro_datasets(
                scopes=eff_scopes,
                lookback_days=lookback_days,
                include_daily_basic=include_daily_basic,
                include_free=True,
                sync_csi300_bars=sync_csi300_bars,
            )
            errs = res.get("errors") or {}
            for err_k, err_v in errs.items():
                self.ops_db.safe_record_api_error(
                    source="ops_macro",
                    endpoint=str(err_k),
                    error_type="MacroRefreshError",
                    message=str(err_v),
                    context={"job_name": job_name, "run_id": run_id, "trigger": trigger_source},
                )
            duration = round(time.monotonic() - t0, 2)
            upd = int(res.get("updated_tables", 0))
            rows_cnt = int(res.get("rows_upserted", 0))
            status = "ok" if not errs else ("partial_failed" if upd > 0 else "failed")
            summary = f"宏观增量同步完成 ({','.join(sorted(eff_scopes))}) · 更新 {upd} 表 (+{rows_cnt} 行)" + (
                f" · 告警 {len(errs)} 项" if errs else ""
            )
            alert_sent = False
            if status == "failed" and alert_on_failure:
                outcomes = await self.send_ops_alert(
                    title="Cairn 宏观数据同步告警",
                    job_name=job_name,
                    summary=summary,
                    failed_items=[{"target": k, "attempts": 1, "error": v} for k, v in list(errs.items())[:5]],
                    total_items=len(eff_scopes),
                    failed_count=len(errs),
                    max_retries=1,
                    retries_total=0,
                    duration_seconds=duration,
                    trigger_source=trigger_source,
                )
                alert_sent = any(outcomes.values())

            self.ops_db.finish_job_run(
                run_id,
                status=status,
                total_items=upd + len(errs),
                succeeded_items=upd,
                failed_items=len(errs),
                alert_sent=alert_sent,
                summary=summary,
                error_message=next(iter(errs.values()), ""),
                duration_seconds=duration,
                meta={"scopes": sorted(eff_scopes), "updated_tables": upd, "rows_upserted": rows_cnt},
            )
            return {
                "run_id": run_id,
                "job_name": job_name,
                "status": status,
                "ok": status == "ok",
                "duration_seconds": duration,
                "summary": summary,
                **res,
            }
        except Exception as exc:
            duration = round(time.monotonic() - t0, 2)
            self.ops_db.safe_record_api_error(
                source="ops_macro",
                endpoint="macro:sync",
                error_type=type(exc).__name__,
                message=str(exc),
                context={"job_name": job_name, "run_id": run_id, "trigger": trigger_source},
            )
            self.ops_db.finish_job_run(
                run_id,
                status="failed",
                total_items=len(eff_scopes),
                succeeded_items=0,
                failed_items=1,
                summary=f"宏观同步失败: {str(exc)[:140]}",
                error_message=str(exc),
                duration_seconds=duration,
            )
            return {
                "run_id": run_id,
                "job_name": job_name,
                "status": "failed",
                "ok": False,
                "duration_seconds": duration,
                "error": str(exc),
                "summary": f"宏观同步失败: {str(exc)[:140]}",
            }

    async def run_catalog_sync(
        self,
        *,
        markets: tuple[str, ...] = ("CN", "HK", "US"),
        max_retries: int = 15,
        base_delay: float = 2.0,
        max_delay: float = 30.0,
        trigger_source: str = "cli",
        alert_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Run symbol catalog sync with retries, `cairn_ops.sqlite` logging, and failure alerting."""
        job_name = "catalog_sync"
        t0 = time.monotonic()
        run_id = self.ops_db.start_job_run(
            job_name=job_name,
            trigger_source=trigger_source,
            total_items=len(markets),
            meta={"markets": list(markets), "max_retries": max_retries},
        )

        try:
            async def _do_catalog():
                return await self.data_sync_service.sync_catalog(
                    markets=markets,
                    universe_path=self.settings.universe_file,
                )

            res, retries_used = await retry_async(
                _do_catalog,
                max_retries=max_retries,
                base_delay=base_delay,
                max_delay=max_delay,
                sleep_fn=self._sleep_fn,
            )
            duration = round(time.monotonic() - t0, 2)
            for w in res.warnings:
                self.ops_db.safe_record_api_error(
                    source="ops_catalog",
                    endpoint="catalog:warning",
                    error_type="CatalogSyncWarning",
                    message=w,
                    context={"job_name": job_name, "run_id": run_id},
                )
            mkt_parts = " / ".join(
                f"{k} {int(v):,}" for k, v in (res.by_market or {}).items()
            )
            summary = f"目录同步完成，共 {res.total_catalog_size:,} 条" + (f"（{mkt_parts}）" if mkt_parts else "")
            self.ops_db.finish_job_run(
                run_id,
                status="ok",
                total_items=len(markets),
                succeeded_items=len(markets),
                failed_items=0,
                retries_total=retries_used,
                alert_sent=False,
                summary=summary,
                duration_seconds=duration,
            )
            return {
                "run_id": run_id,
                "job_name": job_name,
                "status": "ok",
                "ok": True,
                "total_catalog_size": res.total_catalog_size,
                "by_market": res.by_market,
                "warnings": res.warnings,
                "retries_total": retries_used,
                "duration_seconds": duration,
                "summary": summary,
            }
        except RetryExhaustedError as exc:
            duration = round(time.monotonic() - t0, 2)
            err_msg = str(exc.last_error)
            self.ops_db.safe_record_api_error(
                source="ops_catalog",
                endpoint="catalog:sync",
                error_type=type(exc.last_error).__name__,
                message=err_msg,
                duration_ms=duration * 1000.0,
                context={
                    "job_name": job_name,
                    "run_id": run_id,
                    "attempts": exc.attempts,
                    "retries_used": exc.retries_used,
                    "max_retries": max_retries,
                },
            )
            failed_items = [{"target": "symbol_catalog", "attempts": exc.attempts, "error": err_msg}]
            alert_sent = False
            if alert_on_failure:
                outcomes = await self.send_ops_alert(
                    title="Cairn 证券目录同步告警",
                    job_name=job_name,
                    summary=f"证券目录同步重试 {exc.retries_used} 次后仍失败：{err_msg[:140]}",
                    failed_items=failed_items,
                    total_items=len(markets),
                    failed_count=1,
                    max_retries=max_retries,
                    retries_total=exc.retries_used,
                    duration_seconds=duration,
                    trigger_source=trigger_source,
                )
                alert_sent = any(outcomes.values())
            self.ops_db.finish_job_run(
                run_id,
                status="failed",
                total_items=len(markets),
                succeeded_items=0,
                failed_items=1,
                retries_total=exc.retries_used,
                alert_sent=alert_sent,
                summary=f"证券目录同步失败（重试 {exc.retries_used} 次）",
                error_message=err_msg,
                duration_seconds=duration,
            )
            return {
                "run_id": run_id,
                "job_name": job_name,
                "status": "failed",
                "ok": False,
                "error": err_msg,
                "retries_total": exc.retries_used,
                "alert_sent": alert_sent,
                "duration_seconds": duration,
            }

    async def run_gap_repair(
        self,
        *,
        markets: set[Market] | None = None,
        symbols: list[str] | None = None,
        lookback_days: int = 14,
        max_retries: int = 15,
        base_delay: float = 2.0,
        max_delay: float = 30.0,
        tail_recovery_attempts: int = 3,
        trigger_source: str = "cli",
        alert_on_failure: bool = True,
        dry_run: bool = False,
        universe_path: Path | None = None,
    ) -> dict[str, Any]:
        """Audit 1m cache for interior missing bars / power-outage holes and repair via Longbridge."""
        audit = self.data_sync_service.audit_gaps(
            markets=markets,
            symbols=symbols,
            lookback_days=lookback_days,
            include_verified=False,
            universe_path=universe_path,
        )
        raw_gaps: list[BarGap] = list(audit["gaps"])

        if dry_run:
            return {
                "dry_run": True,
                "ok": True,
                "status": "ok",
                **{k: v for k, v in audit.items() if k != "gaps"},
                "gaps": [g.to_dict() for g in raw_gaps],
            }

        # Group gaps by (symbol, trade_date) so multiple missing minutes on one day take 1 API call
        grouped: dict[tuple[str, str], list[BarGap]] = {}
        for g in raw_gaps:
            grouped.setdefault((g.symbol, g.trade_date), []).append(g)

        job_name = "daily_gap_check"
        total_clusters = len(grouped)
        t0 = time.monotonic()
        run_id = self.ops_db.start_job_run(
            job_name=job_name,
            trigger_source=trigger_source,
            total_items=total_clusters,
            meta={
                "lookback_days": lookback_days,
                "scanned_symbols": audit["scanned_symbols"],
                "cached_symbols": audit["cached_symbols"],
                "gaps_detected": len(raw_gaps),
                "missing_minutes": audit["total_missing_minutes"],
                "max_retries": max_retries,
            },
        )

        if total_clusters == 0:
            duration = round(time.monotonic() - t0, 2)
            summary = (
                f"巡检 {audit['cached_symbols']} 只标的（近 {lookback_days} 天），"
                f"未发现未核实 1m 缺口，无需补拉"
            )
            self.ops_db.finish_job_run(
                run_id,
                status="ok",
                total_items=0,
                succeeded_items=0,
                failed_items=0,
                summary=summary,
                duration_seconds=duration,
            )
            return {
                "run_id": run_id,
                "job_name": job_name,
                "status": "ok",
                "ok": True,
                "dry_run": False,
                "scanned_symbols": audit["scanned_symbols"],
                "cached_symbols": audit["cached_symbols"],
                "gaps_detected": 0,
                "clusters_total": 0,
                "clusters_succeeded": 0,
                "repaired_gaps": 0,
                "verified_empty_gaps": 0,
                "bars_added": 0,
                "api_calls": 0,
                "retries_total": 0,
                "failed_count": 0,
                "failed_items": [],
                "alert_sent": False,
                "duration_seconds": duration,
                "summary": summary,
            }

        clusters_ok = 0
        repaired_gaps = 0
        verified_empty_gaps = 0
        bars_added = 0
        api_calls = 0
        retries_total = 0
        tail_recovered = 0
        failed_items: list[dict[str, Any]] = []
        aborted_reason = ""
        alert_sent = False
        eff_tail_attempts = max(0, int(tail_recovery_attempts)) if max_retries > 0 else 0
        tail_max_retries = min(max_retries, max(0, eff_tail_attempts - 1))
        deferred_clusters: list[dict[str, Any]] = []
        clusters_ok_after_failure = False

        def _record_gap_failure(
            *,
            sym: str,
            trade_date: str,
            day_gaps: list[BarGap],
            err: Exception,
            attempts: int,
            retries_used: int,
            non_retryable: bool,
            item_ms: float,
            tail_recovery_attempted: bool,
        ) -> None:
            err_msg = str(err)
            self.ops_db.safe_record_api_error(
                source="ops_gap_repair",
                endpoint=f"{sym}:{trade_date}",
                error_type=type(err).__name__,
                message=err_msg,
                duration_ms=item_ms,
                context={
                    "job_name": job_name,
                    "run_id": run_id,
                    "symbol": sym,
                    "trade_date": trade_date,
                    "gap_count": len(day_gaps),
                    "attempts": attempts,
                    "retries_used": retries_used,
                    "max_retries": max_retries,
                    "non_retryable": non_retryable,
                    "tail_recovery_attempted": tail_recovery_attempted,
                    "trigger": trigger_source,
                },
            )
            failed_items.append(
                {
                    "target": f"{sym} ({trade_date})",
                    "symbol": sym,
                    "trade_date": trade_date,
                    "attempts": attempts,
                    "retries_used": retries_used,
                    "error": err_msg,
                }
            )

        for idx, ((sym, trade_date), day_gaps) in enumerate(sorted(grouped.items()), 1):
            if aborted_reason:
                break

            async def _do_repair(
                _sym: str = sym,
                _gaps: list[BarGap] = day_gaps,
            ) -> dict[str, Any]:
                return await self.data_sync_service.repair_symbol_day_gaps(
                    symbol=_sym,
                    gaps=_gaps,
                    allow_interactive_oauth=(trigger_source == "cli"),
                )

            t_item = time.monotonic()
            try:
                rres, r_used = await retry_async(
                    _do_repair,
                    max_retries=max_retries,
                    base_delay=base_delay,
                    max_delay=max_delay,
                    sleep_fn=self._sleep_fn,
                )
                clusters_ok += 1
                if deferred_clusters:
                    clusters_ok_after_failure = True
                retries_total += r_used
                repaired_gaps += int(rres["repaired_gaps"])
                verified_empty_gaps += int(rres["verified_empty_gaps"])
                bars_added += int(rres["bars_added"])
                api_calls += int(rres["api_calls"])
                self.console.print(
                    f"[dim][{idx}/{total_clusters}][/dim] [cyan]{sym}[/cyan] {trade_date} "
                    f"补洞 +{rres['bars_added']} bars · 修复 {rres['repaired_gaps']} 缺口 · "
                    f"核实无成交 {rres['verified_empty_gaps']} 缺口"
                )
            except RetryExhaustedError as exc:
                item_ms = (time.monotonic() - t_item) * 1000.0
                is_abort = isinstance(exc.last_error, (QuotaBudgetExceededError, AuthRequiredError))
                if exc.non_retryable or is_abort or eff_tail_attempts <= 0:
                    retries_total += exc.retries_used
                    _record_gap_failure(
                        sym=sym,
                        trade_date=trade_date,
                        day_gaps=day_gaps,
                        err=exc.last_error,
                        attempts=exc.attempts,
                        retries_used=exc.retries_used,
                        non_retryable=exc.non_retryable,
                        item_ms=item_ms,
                        tail_recovery_attempted=False,
                    )
                    if is_abort:
                        aborted_reason = str(exc.last_error)
                        break
                else:
                    deferred_clusters.append(
                        {
                            "sym": sym,
                            "trade_date": trade_date,
                            "day_gaps": day_gaps,
                            "coro_fn": _do_repair,
                            "exc": exc,
                            "item_ms": item_ms,
                        }
                    )

        if deferred_clusters:
            can_tail_recover = (
                not aborted_reason
                and clusters_ok_after_failure
                and eff_tail_attempts > 0
            )
            if can_tail_recover:
                self.console.print(
                    f"[cyan]↻ 链路已恢复，开始尾轮补洞 {len(deferred_clusters)} 组暂挂任务...[/cyan]"
                )
                for item in deferred_clusters:
                    orig_exc: RetryExhaustedError = item["exc"]
                    if aborted_reason:
                        retries_total += orig_exc.retries_used
                        _record_gap_failure(
                            sym=item["sym"],
                            trade_date=item["trade_date"],
                            day_gaps=item["day_gaps"],
                            err=orig_exc.last_error,
                            attempts=orig_exc.attempts,
                            retries_used=orig_exc.retries_used,
                            non_retryable=orig_exc.non_retryable,
                            item_ms=item["item_ms"],
                            tail_recovery_attempted=False,
                        )
                        continue

                    t_tail = time.monotonic()
                    try:
                        rres, r_tail = await retry_async(
                            item["coro_fn"],
                            max_retries=tail_max_retries,
                            base_delay=base_delay,
                            max_delay=max_delay,
                            sleep_fn=self._sleep_fn,
                        )
                        clusters_ok += 1
                        tail_recovered += 1
                        retries_total += orig_exc.retries_used + 1 + r_tail
                        repaired_gaps += int(rres["repaired_gaps"])
                        verified_empty_gaps += int(rres["verified_empty_gaps"])
                        bars_added += int(rres["bars_added"])
                        api_calls += int(rres["api_calls"])
                        self.console.print(
                            f"[green]✓ 尾轮补洞恢复: {item['sym']} {item['trade_date']} "
                            f"+{rres['bars_added']} bars · 修复 {rres['repaired_gaps']} 缺口 · "
                            f"核实无成交 {rres['verified_empty_gaps']} 缺口[/green]"
                        )
                    except RetryExhaustedError as exc2:
                        tail_ms = (time.monotonic() - t_tail) * 1000.0
                        total_attempts = orig_exc.attempts + exc2.attempts
                        total_retries = orig_exc.retries_used + exc2.attempts
                        retries_total += total_retries
                        _record_gap_failure(
                            sym=item["sym"],
                            trade_date=item["trade_date"],
                            day_gaps=item["day_gaps"],
                            err=exc2.last_error,
                            attempts=total_attempts,
                            retries_used=total_retries,
                            non_retryable=exc2.non_retryable,
                            item_ms=item["item_ms"] + tail_ms,
                            tail_recovery_attempted=True,
                        )
                        if isinstance(exc2.last_error, (QuotaBudgetExceededError, AuthRequiredError)):
                            aborted_reason = str(exc2.last_error)
            else:
                for item in deferred_clusters:
                    orig_exc = item["exc"]
                    retries_total += orig_exc.retries_used
                    _record_gap_failure(
                        sym=item["sym"],
                        trade_date=item["trade_date"],
                        day_gaps=item["day_gaps"],
                        err=orig_exc.last_error,
                        attempts=orig_exc.attempts,
                        retries_used=orig_exc.retries_used,
                        non_retryable=orig_exc.non_retryable,
                        item_ms=item["item_ms"],
                        tail_recovery_attempted=False,
                    )

        duration = round(time.monotonic() - t0, 2)
        self.ops_db.prune_old_errors()

        if not failed_items:
            status = "ok"
            summary = (
                f"巡检 {audit['cached_symbols']} 只标的，检出 {len(raw_gaps)} 处缺口："
                f"成功补齐 {repaired_gaps} 处 (+{bars_added} bars)，核实源头无成交 {verified_empty_gaps} 处"
            )
        elif clusters_ok > 0:
            status = "partial_failed"
            summary = (
                f"补洞部分失败：{clusters_ok}/{total_clusters} 组完成（+{bars_added} bars），"
                f"失败 {len(failed_items)} 组"
            )
        else:
            status = "failed"
            summary = f"补洞失败：0/{total_clusters} 成功，失败 {len(failed_items)} 组"

        if failed_items and alert_on_failure:
            outcomes = await self.send_ops_alert(
                title="Cairn 分钟线缺口补全告警",
                job_name=job_name,
                summary=summary,
                failed_items=failed_items,
                total_items=total_clusters,
                failed_count=len(failed_items),
                max_retries=max_retries,
                retries_total=retries_total,
                duration_seconds=duration,
                trigger_source=trigger_source,
                severity="error",
            )
            alert_sent = any(outcomes.values())

        self.ops_db.finish_job_run(
            run_id,
            status=status,
            total_items=total_clusters,
            succeeded_items=clusters_ok,
            failed_items=len(failed_items),
            retries_total=retries_total,
            alert_sent=alert_sent,
            summary=summary,
            error_message=aborted_reason or (failed_items[0]["error"] if failed_items else ""),
            duration_seconds=duration,
            meta={
                "lookback_days": lookback_days,
                "gaps_detected": len(raw_gaps),
                "repaired_gaps": repaired_gaps,
                "verified_empty_gaps": verified_empty_gaps,
                "bars_added": bars_added,
                "api_calls": api_calls,
                "tail_recovered": tail_recovered,
            },
        )

        return {
            "run_id": run_id,
            "job_name": job_name,
            "status": status,
            "ok": status == "ok",
            "dry_run": False,
            "scanned_symbols": audit["scanned_symbols"],
            "cached_symbols": audit["cached_symbols"],
            "gaps_detected": len(raw_gaps),
            "clusters_total": total_clusters,
            "clusters_succeeded": clusters_ok,
            "repaired_gaps": repaired_gaps,
            "verified_empty_gaps": verified_empty_gaps,
            "bars_added": bars_added,
            "api_calls": api_calls,
            "retries_total": retries_total,
            "tail_recovered": tail_recovered,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
            "alert_sent": alert_sent,
            "duration_seconds": duration,
            "summary": summary,
        }

    # --- macOS launchd Recurring Data Sync Schedules ---

    def recommended_us_sync_hm(self, now_utc: datetime | None = None) -> tuple[int, int]:
        """Return recommended CST (hour, minute) for daily US sync.

        - RTH-only (`session=intraday`): 06:45 CST (after 16:00 ET regular close year-round).
        - 23/5 extended (`session=all`): inside the 20:00–21:00 ET daily maintenance window
          (08:15 CST during EDT / 09:15 CST during EST) so post-market bars are fully closed.
        """
        has_us_all = False
        try:
            for row in self.state_db.list_sync_coverage():
                sym = str(row.get("symbol") or "").upper()
                if sym.endswith(".US") and str(row.get("session") or "").lower() == TradeSessionFilter.ALL.value:
                    has_us_all = True
                    break
        except Exception:
            has_us_all = False
        if not has_us_all:
            return (6, 45)
        ref = now_utc or datetime.now(timezone.utc)
        us_tz = MARKET_TIMEZONES[Market.US]
        is_dst = bool(ref.astimezone(us_tz).dst())
        return (8, 15) if is_dst else (9, 15)

    def _schedule_specs(
        self,
        *,
        apac_hm: tuple[int, int] = (16, 45),
        us_hm: tuple[int, int] = (6, 45),
        gap_check_hm: tuple[int, int] = (7, 30),
        catalog_weekday_hm: tuple[int, int, int] = (0, 3, 30),
        max_retries: int = 15,
    ) -> list[dict[str, Any]]:
        cairn_argv = _resolve_cairn_program_args()
        logs_dir = self.settings.cairn_logs_dir
        return [
            {
                "name": "daily-sync-apac",
                "label": DAILY_APAC_LABEL,
                "description": f"每天 {apac_hm[0]:02d}:{apac_hm[1]:02d} Longbridge 增量同步 A股/港股 (1m + 日线 + 除权)",
                "calendar": {"Hour": int(apac_hm[0]), "Minute": int(apac_hm[1])},
                "argv": [
                    "/usr/bin/caffeinate",
                    "-i",
                    *cairn_argv,
                    "ops",
                    "sync-daily",
                    "--markets",
                    "CN,HK",
                    "--max-retries",
                    str(max_retries),
                    "--trigger",
                    "launchd",
                ],
                "log_path": logs_dir / "daily-sync-apac.log",
            },
            {
                "name": "daily-sync-us",
                "label": DAILY_US_LABEL,
                "description": f"每天 {us_hm[0]:02d}:{us_hm[1]:02d} Longbridge 增量同步 美股 (1m + 日线 + 除权)",
                "calendar": {"Hour": int(us_hm[0]), "Minute": int(us_hm[1])},
                "argv": [
                    "/usr/bin/caffeinate",
                    "-i",
                    *cairn_argv,
                    "ops",
                    "sync-daily",
                    "--markets",
                    "US",
                    "--max-retries",
                    str(max_retries),
                    "--trigger",
                    "launchd",
                ],
                "log_path": logs_dir / "daily-sync-us.log",
            },
            {
                "name": "daily-gap-check",
                "label": DAILY_GAP_CHECK_LABEL,
                "description": f"每天 {gap_check_hm[0]:02d}:{gap_check_hm[1]:02d} 三地 1m 分钟线缺口巡检与精确补洞 (近 14 天)",
                "calendar": {"Hour": int(gap_check_hm[0]), "Minute": int(gap_check_hm[1])},
                "argv": [
                    "/usr/bin/caffeinate",
                    "-i",
                    *cairn_argv,
                    "ops",
                    "repair-gaps",
                    "--lookback-days",
                    "14",
                    "--max-retries",
                    str(max_retries),
                    "--trigger",
                    "launchd",
                ],
                "log_path": logs_dir / "daily-gap-check.log",
            },
            {
                "name": "catalog-sync",
                "label": CATALOG_SYNC_LABEL,
                "description": f"每周日 {catalog_weekday_hm[1]:02d}:{catalog_weekday_hm[2]:02d} 全市场证券名称目录同步（零配额）",
                "calendar": {
                    "Weekday": int(catalog_weekday_hm[0]),
                    "Hour": int(catalog_weekday_hm[1]),
                    "Minute": int(catalog_weekday_hm[2]),
                },
                "argv": [
                    "/usr/bin/caffeinate",
                    "-i",
                    *cairn_argv,
                    "ops",
                    "sync-catalog",
                    "--max-retries",
                    str(max_retries),
                    "--trigger",
                    "launchd",
                ],
                "log_path": logs_dir / "catalog-sync.log",
            },
        ]

    def build_schedule_plist(self, spec: dict[str, Any]) -> dict[str, Any]:
        home = str(Path.home())
        return {
            "Label": spec["label"],
            "ProgramArguments": spec["argv"],
            "StartCalendarInterval": spec["calendar"],
            "RunAtLoad": False,
            "KeepAlive": False,
            "WorkingDirectory": str(self.settings.cairn_home),
            "StandardOutPath": str(spec["log_path"]),
            "StandardErrorPath": str(spec["log_path"]),
            "Nice": 10,
            "ProcessType": "Background",
            "EnvironmentVariables": {
                "CAIRN_HOME": str(self.settings.cairn_home),
                "HOME": home,
                "PATH": DEFAULT_LAUNCHD_PATH.format(home=home),
                "PYTHONUNBUFFERED": "1",
                "COLUMNS": "140",
            },
        }

    def install_schedules(
        self,
        *,
        apac_hm: tuple[int, int] = (16, 45),
        us_hm: tuple[int, int] = (6, 45),
        gap_check_hm: tuple[int, int] = (7, 30),
        catalog_weekday_hm: tuple[int, int, int] = (0, 3, 30),
        max_retries: int = 15,
    ) -> list[dict[str, Any]]:
        if self._platform != "darwin":
            raise RuntimeError("定时同步守护安装仅支持 macOS launchd。")

        uid = os.getuid()
        domain = f"gui/{uid}"
        self._launchagents_dir.mkdir(parents=True, exist_ok=True)
        self.settings.cairn_logs_dir.mkdir(parents=True, exist_ok=True)

        results: list[dict[str, Any]] = []
        for spec in self._schedule_specs(
            apac_hm=apac_hm,
            us_hm=us_hm,
            gap_check_hm=gap_check_hm,
            catalog_weekday_hm=catalog_weekday_hm,
            max_retries=max_retries,
        ):
            label = spec["label"]
            plist_path = self._launchagents_dir / f"{label}.plist"
            payload = self.build_schedule_plist(spec)
            tmp = plist_path.with_suffix(".plist.tmp")
            with open(tmp, "wb") as fp:
                plistlib.dump(payload, fp, fmt=plistlib.FMT_XML, sort_keys=True)
            os.replace(tmp, plist_path)

            self._runner(["launchctl", "bootout", f"{domain}/{label}"], 10.0)
            boot = self._runner(["launchctl", "bootstrap", domain, str(plist_path)], 15.0)
            if boot.returncode != 0:
                legacy = self._runner(["launchctl", "load", "-w", str(plist_path)], 15.0)
                if legacy.returncode != 0:
                    err = (boot.stderr or legacy.stderr or "launchctl bootstrap failed").strip()
                    raise RuntimeError(f"启用 {label} 失败: {err}")

            results.append(
                {
                    "name": spec["name"],
                    "label": label,
                    "description": spec["description"],
                    "plist_path": str(plist_path),
                    "log_path": str(spec["log_path"]),
                    "loaded": True,
                }
            )
        return results

    def uninstall_schedules(self) -> list[str]:
        if self._platform != "darwin":
            return []
        uid = os.getuid()
        domain = f"gui/{uid}"
        removed: list[str] = []
        for label in (DAILY_APAC_LABEL, DAILY_US_LABEL, DAILY_GAP_CHECK_LABEL, CATALOG_SYNC_LABEL):
            self._runner(["launchctl", "bootout", f"{domain}/{label}"], 10.0)
            plist_path = self._launchagents_dir / f"{label}.plist"
            if plist_path.exists():
                try:
                    plist_path.unlink()
                except OSError:
                    pass
                removed.append(label)
        return removed

    def get_schedules_status(self) -> list[dict[str, Any]]:
        supported = self._platform == "darwin"
        uid = os.getuid() if supported else 0
        out: list[dict[str, Any]] = []
        for spec in self._schedule_specs():
            label = spec["label"]
            plist_path = self._launchagents_dir / f"{label}.plist"
            exists = plist_path.is_file()
            loaded = False
            schedule_desc = spec["description"]
            if exists:
                try:
                    with open(plist_path, "rb") as fp:
                        pdata = plistlib.load(fp)
                    cal = pdata.get("StartCalendarInterval")
                    if isinstance(cal, dict) and "Hour" in cal and "Minute" in cal:
                        if "Weekday" in cal:
                            wd_names = {0: "日", 1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}
                            wd_label = wd_names.get(int(cal["Weekday"]), str(cal["Weekday"]))
                            schedule_desc = f"每周{wd_label} {int(cal['Hour']):02d}:{int(cal['Minute']):02d}"
                        else:
                            schedule_desc = f"每天 {int(cal['Hour']):02d}:{int(cal['Minute']):02d}"
                except Exception:
                    pass
            if supported and exists:
                chk = self._runner(["launchctl", "print", f"gui/{uid}/{label}"], 10.0)
                loaded = chk.returncode == 0
            out.append(
                {
                    "name": spec["name"],
                    "label": label,
                    "installed": exists,
                    "loaded": loaded,
                    "schedule": schedule_desc,
                    "plist_path": str(plist_path),
                    "log_path": str(spec["log_path"]),
                }
            )
        return out
