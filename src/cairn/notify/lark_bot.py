"""Native Feishu/Lark Self-Built App integration via official `lark-oapi` SDK.

Architecture (same dual-channel pattern as lark-cli / botmux):
- Outbound (Cairn -> Feishu): Official OpenAPI `POST /open-apis/im/v1/messages`
  via `lark.Client` (`App ID` + `App Secret` auto-managed `tenant_access_token`).
  Sends Feishu Card 2.0 interactive cards with KPI rows, native tables, and action buttons.
- Inbound (Feishu -> Cairn): Official WebSocket long connection (`lark.ws.Client`)
  for `im.message.receive_v1` and `card.action.trigger` — zero public IP / ngrok
  required! Runs on a dedicated daemon thread with an isolated event loop so it
  never collides with Cairn's main Longbridge asyncio loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    ListChatRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackCard,
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from rich.console import Console

from cairn.core.models import Market, Period, Signal
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.cards import (
    QuoteSnapshot,
    build_ai_config_card,
    build_backtest_card,
    build_backup_card,
    build_cache_card,
    build_catalog_search_card,
    build_catalog_sync_card,
    build_doctor_card,
    build_help_card,
    build_notice_card,
    build_notification_card,
    build_ping_card,
    build_quota_card,
    build_quote_card,
    build_signal_card,
    build_status_card,
    build_sync_card,
    build_watchlist_card,
)
from cairn.notify.channel import NotificationChannel, NotificationKind, NotificationMessage
from cairn.notify.dispatcher import BaseNotifier, SignalDispatcher
from cairn.notify.slash_commands import (
    CAIRN_SLASH_COMMANDS,
    LarkSlashCommandManager,
    SlashCommandSpec,
    SlashCommandSyncReport,
)

MENTION_RE = re.compile(r"@_user_\d+\s*")
_RECEIVE_ID_SPLIT_RE = re.compile(r"[,，;\n\s]+")


def resolve_lark_domain(domain_name: str) -> str:
    return lark.LARK_DOMAIN if domain_name.strip().lower() == "lark" else lark.FEISHU_DOMAIN


def parse_receive_ids(raw: str | Sequence[str] | None) -> list[str]:
    """Parse one or more Feishu receive_ids, preserving order and deduplicating."""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        s = raw.strip()
        if s:
            tokens = _RECEIVE_ID_SPLIT_RE.split(s)
    else:
        for item in raw:
            if not item:
                continue
            s = str(item).strip()
            if s:
                tokens.extend(_RECEIVE_ID_SPLIT_RE.split(s))
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        t = tok.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def infer_receive_id_type(receive_id: str, configured: str = "auto") -> str:
    mode = configured.strip().lower()
    if mode and mode != "auto":
        return mode
    rid = receive_id.strip()
    if rid.startswith("oc_"):
        return "chat_id"
    if rid.startswith("ou_"):
        return "open_id"
    if rid.startswith("on_"):
        return "union_id"
    return "user_id"


@dataclass(frozen=True)
class FeishuTarget:
    """One outbound Feishu recipient (DM `open_id` or group `chat_id`) with routing rules."""

    receive_id: str
    name: str = ""
    receive_id_type: str = "auto"
    enabled: bool = True
    strategies: tuple[str, ...] = ()
    receive_all: bool = True
    receive_ops_alerts: bool = False
    is_default: bool = False

    def matches_strategy(self, strategy_keys: set[str]) -> bool:
        if not self.enabled:
            return False
        if self.receive_all:
            return True
        if not strategy_keys:
            return False
        subscribed = {s.strip().lower() for s in self.strategies if s.strip()}
        return bool(subscribed & strategy_keys)


def merge_feishu_targets(
    default_receive_id: str,
    configured_targets: Sequence[dict[str, Any]] | None = None,
    *,
    default_receive_id_type: str = "auto",
) -> list[FeishuTarget]:
    """Merge `.env` default `CAIRN_FEISHU_RECEIVE_ID` targets with SQLite `feishu_targets` rows."""
    default_ids = parse_receive_ids(default_receive_id)
    db_rows = list(configured_targets or [])
    db_by_id: dict[str, dict[str, Any]] = {}
    for row in db_rows:
        rid = str(row.get("receive_id") or "").strip()
        if rid and rid not in db_by_id:
            db_by_id[rid] = row

    merged: list[FeishuTarget] = []
    seen: set[str] = set()

    for rid in default_ids:
        seen.add(rid)
        row = db_by_id.get(rid)
        if row is not None:
            merged.append(
                FeishuTarget(
                    receive_id=rid,
                    name=str(row.get("name") or "").strip(),
                    receive_id_type=str(row.get("receive_id_type") or default_receive_id_type).strip().lower() or "auto",
                    enabled=bool(row.get("enabled", True)),
                    strategies=tuple(str(s).strip() for s in (row.get("strategies") or []) if str(s).strip()),
                    receive_all=bool(row.get("receive_all", True)),
                    receive_ops_alerts=bool(row.get("receive_ops_alerts", True)),
                    is_default=True,
                )
            )
        else:
            default_label = "默认群聊" if rid.startswith("oc_") else ("默认私聊" if rid.startswith("ou_") else "默认目标")
            merged.append(
                FeishuTarget(
                    receive_id=rid,
                    name=default_label,
                    receive_id_type=default_receive_id_type.strip().lower() or "auto",
                    enabled=True,
                    strategies=(),
                    receive_all=True,
                    receive_ops_alerts=True,
                    is_default=True,
                )
            )

    for row in db_rows:
        rid = str(row.get("receive_id") or "").strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        merged.append(
            FeishuTarget(
                receive_id=rid,
                name=str(row.get("name") or "").strip(),
                receive_id_type=str(row.get("receive_id_type") or "auto").strip().lower() or "auto",
                enabled=bool(row.get("enabled", True)),
                strategies=tuple(str(s).strip() for s in (row.get("strategies") or []) if str(s).strip()),
                receive_all=bool(row.get("receive_all", False)),
                receive_ops_alerts=bool(row.get("receive_ops_alerts", False)),
                is_default=False,
            )
        )

    return merged


_TRANSIENT_LARK_CODES: frozenset[int] = frozenset(
    {
        2200,      # internal server error
        99991400,  # request rate limit / busy
        99991401,
        99991403,
        99991429,  # too many requests
        1061045,   # transient service unavailable
        1254290,   # too many requests
    }
)


class LarkAppNotifier(NotificationChannel):
    """Outbound Feishu channel using official `lark-oapi` Self-Built App OpenAPI.

    Supports single-target `.env` configuration as well as multi-group per-strategy
    routing via `targets: Sequence[FeishuTarget]`.
    """

    name = "feishu_app"
    channel_key = "feishu"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        receive_id: str | Sequence[str] = "",
        receive_id_type: str = "auto",
        domain: str = "feishu",
        client: Any | None = None,
        max_retries: int = 2,
        retry_backoff: float = 1.0,
        targets: Sequence[FeishuTarget] | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self._configured_receive_id_type = receive_id_type.strip().lower() or "auto"
        if targets is not None:
            self.targets: list[FeishuTarget] = list(targets)
        else:
            parsed_ids = parse_receive_ids(receive_id)
            self.targets = [
                FeishuTarget(
                    receive_id=rid,
                    receive_id_type=self._configured_receive_id_type,
                    enabled=True,
                    strategies=(),
                    receive_all=True,
                    receive_ops_alerts=True,
                    is_default=True,
                )
                for rid in parsed_ids
            ]
        self.receive_ids: list[str] = [t.receive_id for t in self.targets if t.enabled]
        self.receive_id: str = ",".join(self.receive_ids)
        first_target = self.targets[0] if self.targets else None
        self.receive_id_type = (
            infer_receive_id_type(first_target.receive_id, first_target.receive_id_type)
            if first_target is not None
            else infer_receive_id_type("", self._configured_receive_id_type)
        )
        self.domain_url = resolve_lark_domain(domain)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self.last_error: str = ""
        self.last_errors: dict[str, str] = {}
        self.last_results: dict[str, bool] = {}
        self._client = client or (
            lark.Client.builder()
            .app_id(self.app_id)
            .app_secret(self.app_secret)
            .domain(self.domain_url)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def resolve_targets(self, message: NotificationMessage) -> list[FeishuTarget]:
        """Resolve which FeishuTarget recipients should receive `message`."""
        explicit_raw = message.metadata.get("feishu_target_ids")
        if explicit_raw:
            explicit_ids = parse_receive_ids(explicit_raw)
            by_id = {t.receive_id: t for t in self.targets}
            return [
                by_id.get(
                    rid,
                    FeishuTarget(
                        receive_id=rid,
                        receive_id_type="auto",
                        enabled=True,
                        receive_all=True,
                    ),
                )
                for rid in explicit_ids
            ]

        enabled = [t for t in self.targets if t.enabled]
        if not enabled:
            return []

        if message.kind == NotificationKind.TEST:
            defaults = [t for t in enabled if t.is_default]
            return defaults or enabled

        if message.kind == NotificationKind.ALERT:
            return [t for t in enabled if t.receive_ops_alerts]

        inst = str(message.metadata.get("strategy_instance") or "").strip()
        stype = str(message.metadata.get("strategy_type") or "").strip()
        sig_strat = str(message.signal.strategy).strip() if message.signal is not None else ""
        msg_keys = {k.lower() for k in (inst, stype, sig_strat) if k}
        return [t for t in enabled if t.matches_strategy(msg_keys)]

    def accepts_message(self, message: NotificationMessage) -> bool:
        if not (self.app_id and self.app_secret) or not self.targets:
            return True
        return bool(self.resolve_targets(message))

    def render(self, message: NotificationMessage) -> tuple[dict[str, Any], str | None, list[FeishuTarget]]:
        card = build_notification_card(message)
        idem_uuid = (
            hashlib.md5(message.signal.signal_id.encode("utf-8")).hexdigest()
            if message.signal is not None
            else None
        )
        matched_targets = self.resolve_targets(message)
        return card, idem_uuid, matched_targets

    @staticmethod
    def _target_idem_uuid(
        idem_uuid: str | None,
        target_id: str,
        total_targets: int,
    ) -> str | None:
        if not idem_uuid:
            return None
        if total_targets <= 1:
            return idem_uuid
        return hashlib.md5(f"{idem_uuid}:{target_id}".encode("utf-8")).hexdigest()

    async def deliver(self, rendered: Any) -> bool:
        if not (self.app_id and self.app_secret):
            self.last_error = "Missing app_id, app_secret, or receive_id"
            self.last_errors = {}
            self.last_results = {}
            return False

        targets: list[FeishuTarget]
        if isinstance(rendered, tuple) and len(rendered) == 3:
            card, idem_uuid, targets = rendered
        elif isinstance(rendered, tuple) and len(rendered) == 2:
            card, idem_uuid = rendered
            targets = [t for t in self.targets if t.enabled]
        else:
            card, idem_uuid = rendered, None
            targets = [t for t in self.targets if t.enabled]

        if not targets:
            if not self.targets:
                self.last_error = "Missing app_id, app_secret, or receive_id"
                self.last_errors = {}
                self.last_results = {}
                return False
            # Targets exist, but routing rules matched zero targets for this message.
            self.last_error = ""
            self.last_errors = {}
            self.last_results = {}
            return True

        card_json = json.dumps(card, ensure_ascii=False)
        return await self._send_to_targets(
            targets=targets,
            msg_type="interactive",
            content=card_json,
            idem_uuid=idem_uuid,
        )

    async def send_card(
        self,
        card: dict[str, Any],
        receive_id: str | Sequence[str] | None = None,
        *,
        ops_alert: bool = False,
    ) -> bool:
        if receive_id is not None:
            explicit_ids = parse_receive_ids(receive_id)
            targets = [
                FeishuTarget(receive_id=rid, receive_id_type="auto", enabled=True)
                for rid in explicit_ids
            ]
        elif ops_alert:
            targets = [t for t in self.targets if t.enabled and t.receive_ops_alerts]
        else:
            targets = [t for t in self.targets if t.enabled]

        if not targets:
            self.last_error = "Missing receive_id"
            self.last_errors = {}
            self.last_results = {}
            return False
        return await self._send_to_targets(
            targets=targets,
            msg_type="interactive",
            content=json.dumps(card, ensure_ascii=False),
            idem_uuid=None,
        )

    async def _send_to_targets(
        self,
        *,
        targets: Sequence[FeishuTarget],
        msg_type: str,
        content: str,
        idem_uuid: str | None = None,
    ) -> bool:
        target_list = list(targets)
        if not target_list:
            self.last_error = "Missing receive_id"
            self.last_errors = {}
            self.last_results = {}
            return False

        total = len(target_list)
        outcomes = await asyncio.gather(
            *(
                self._send_one(
                    receive_id=t.receive_id,
                    msg_type=msg_type,
                    content=content,
                    receive_id_type=t.receive_id_type,
                    idem_uuid=self._target_idem_uuid(idem_uuid, t.receive_id, total),
                )
                for t in target_list
            )
        )
        self.last_results = {}
        self.last_errors = {}
        for t, (ok, err) in zip(target_list, outcomes, strict=True):
            self.last_results[t.receive_id] = ok
            if not ok:
                self.last_errors[t.receive_id] = err or "send failed"

        if self.last_errors:
            if total == 1:
                self.last_error = next(iter(self.last_errors.values()))
            else:
                self.last_error = "; ".join(
                    f"{rid}: {err}" for rid, err in self.last_errors.items()
                )
            return False
        self.last_error = ""
        return True

    async def _send_one(
        self,
        *,
        receive_id: str,
        msg_type: str,
        content: str,
        receive_id_type: str = "auto",
        idem_uuid: str | None = None,
    ) -> tuple[bool, str]:
        rid_type = infer_receive_id_type(receive_id, receive_id_type)
        body_builder = (
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type(msg_type)
            .content(content)
        )
        if idem_uuid:
            body_builder = body_builder.uuid(idem_uuid[:50])

        req = (
            CreateMessageRequest.builder()
            .receive_id_type(rid_type)
            .request_body(body_builder.build())
            .build()
        )
        attempts = self.max_retries + 1
        last_err = ""
        for attempt in range(attempts):
            try:
                resp = await self._client.im.v1.message.acreate(req)
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt + 1 < attempts:
                    if self.retry_backoff > 0:
                        await asyncio.sleep(self.retry_backoff * (2**attempt))
                    continue
                return False, last_err

            if resp.success():
                return True, ""

            last_err = f"code={resp.code}, msg={resp.msg}"
            raw_status = int(getattr(getattr(resp, "raw", None), "status_code", 0) or 0)
            is_transient = (resp.code in _TRANSIENT_LARK_CODES) or (raw_status >= 500)
            if is_transient and attempt + 1 < attempts:
                if self.retry_backoff > 0:
                    await asyncio.sleep(self.retry_backoff * (2**attempt))
                continue
            return False, last_err
        return False, last_err

    async def send_raw(
        self,
        *,
        receive_id: str,
        msg_type: str,
        content: str,
        receive_id_type: str = "auto",
        idem_uuid: str | None = None,
    ) -> bool:
        ok, err = await self._send_one(
            receive_id=receive_id,
            msg_type=msg_type,
            content=content,
            receive_id_type=receive_id_type,
            idem_uuid=idem_uuid,
        )
        self.last_error = err
        self.last_results = {receive_id: ok}
        self.last_errors = {} if ok else {receive_id: err}
        return ok

    async def list_bot_chats(self, *, page_size: int = 50, max_pages: int = 5) -> list[dict[str, str]]:
        """Discover Feishu group chats the Self-Built App bot currently belongs to."""
        if not (self.app_id and self.app_secret):
            raise ValueError("未配置飞书自建应用凭证（CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET）。")
        chats: list[dict[str, str]] = []
        seen: set[str] = set()
        page_token = ""
        for _ in range(max(1, max_pages)):
            builder = ListChatRequest.builder().page_size(min(max(page_size, 1), 100))
            if page_token:
                builder = builder.page_token(page_token)
            resp = await self._client.im.v1.chat.alist(builder.build())
            if not resp.success():
                err = f"code={resp.code}, msg={resp.msg}"
                self.last_error = err
                raise RuntimeError(f"拉取飞书群列表失败（{err}）")
            data = getattr(resp, "data", None)
            items = getattr(data, "items", None) or []
            for item in items:
                cid = str(getattr(item, "chat_id", "") or "").strip()
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                chats.append(
                    {
                        "chat_id": cid,
                        "name": str(getattr(item, "name", "") or "").strip(),
                        "chat_status": str(getattr(item, "chat_status", "") or "").strip(),
                    }
                )
            has_more = bool(getattr(data, "has_more", False))
            next_tok = str(getattr(data, "page_token", "") or "").strip()
            if not has_more or not next_tok:
                break
            page_token = next_tok
        self.last_error = ""
        return chats

    def reply_card_sync(self, message_id: str, card: dict[str, Any]) -> bool:
        """Reply with a Feishu Card 2.0 interactive card from the WS handler thread."""
        content = json.dumps(card, ensure_ascii=False)
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(content)
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.reply(req)
        if resp.success():
            self.last_error = ""
            return True
        self.last_error = f"code={resp.code}, msg={resp.msg}"
        return False


class LarkCommandRouter:
    """Pure command & card-action router returning Feishu Card 2.0 payloads."""

    def __init__(
        self,
        state_db: StateDatabase,
        store: MarketDataStore,
        quota_budget: int,
        execution_mode: str = "signal_only",
        dispatcher: SignalDispatcher | None = None,
        allowed_open_ids: set[str] | None = None,
        quote_fetcher: Callable[[str], Awaitable[QuoteSnapshot | None]] | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        ai_status_provider: Callable[[], dict[str, Any]] | None = None,
        ai_config_updater: Callable[..., dict[str, Any]] | None = None,
        watchlist_provider: Callable[..., dict[str, Any]] | None = None,
        watchlist_adder: Callable[..., dict[str, Any]] | None = None,
        watchlist_remover: Callable[[str], dict[str, Any]] | None = None,
        doctor_runner: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        sync_runner: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        backtest_runner: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        catalog_syncer: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        notify_tester: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
        available_strategies: Sequence[str] | None = None,
        backup_status_provider: Callable[..., dict[str, Any]] | None = None,
        backup_runner: Callable[..., dict[str, Any]] | None = None,
        backup_scheduler: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.state_db = state_db
        self.store = store
        self.quota_budget = quota_budget
        self.execution_mode = execution_mode
        self.dispatcher = dispatcher
        self.allowed_open_ids = {x.strip() for x in (allowed_open_ids or set()) if x.strip()}
        self.quote_fetcher = quote_fetcher
        self.status_provider = status_provider
        self.ai_status_provider = ai_status_provider
        self.ai_config_updater = ai_config_updater
        self.watchlist_provider = watchlist_provider
        self.watchlist_adder = watchlist_adder
        self.watchlist_remover = watchlist_remover
        self.doctor_runner = doctor_runner
        self.sync_runner = sync_runner
        self.backtest_runner = backtest_runner
        self.catalog_syncer = catalog_syncer
        self.notify_tester = notify_tester
        self.available_strategies = tuple(sorted(available_strategies or ()))
        self.backup_status_provider = backup_status_provider
        self.backup_runner = backup_runner
        self.backup_scheduler = backup_scheduler

    def is_authorized(self, open_id: str) -> bool:
        if not self.allowed_open_ids:
            return True
        return open_id.strip() in self.allowed_open_ids

    @staticmethod
    def clean_command_text(raw_text: str) -> str:
        return MENTION_RE.sub("", raw_text).strip()

    def _make_status_card(self) -> dict[str, Any]:
        used = len(self.state_db.get_month_symbols())
        mb = self.store.disk_usage_bytes() / (1024 * 1024)
        paused = self.dispatcher.paused if self.dispatcher else False
        extra = self.status_provider() if self.status_provider else {}
        ai_label = ""
        if self.ai_status_provider is not None:
            try:
                ai_st = self.ai_status_provider()
                ai_label = f"{ai_st.get('model', '')} ({ai_st.get('thinking_level', 'medium')})"
            except Exception:
                ai_label = ""
        return build_status_card(
            execution_mode=self.execution_mode,
            paused=paused,
            quota_used=used,
            quota_budget=self.quota_budget,
            cache_mb=mb,
            subscribed_count=int(extra.get("subscribed_count", 0)),
            bars_received=int(extra.get("bars_received", 0)),
            ai_label=ai_label,
        )

    async def handle_text_command(
        self,
        raw_text: str,
        *,
        sender_open_id: str = "",
        chat_id: str = "",
    ) -> dict[str, Any] | None:
        text = self.clean_command_text(raw_text)
        if not text:
            return None

        parts = text.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/ping", "ping"):
            return build_ping_card(sender_open_id, chat_id)

        if not self.is_authorized(sender_open_id):
            return build_notice_card(
                "未授权操作",
                f"`open_id` (`{sender_open_id}`) 不在 `CAIRN_FEISHU_ALLOWED_OPEN_IDS` 白名单内。",
                template="red",
            )

        if cmd in ("/help", "help", "帮助"):
            return build_help_card()

        if cmd in ("/status", "status", "状态"):
            return self._make_status_card()

        if cmd in ("/quota", "quota", "配额"):
            notice = ""
            if args and args[0].strip().lower() in ("seed", "登记", "add"):
                raw_syms = " ".join(args[1:]).replace("，", ",")
                syms = [s.strip().upper() for s in re.split(r"[\s,]+", raw_syms) if s.strip()]
                if not syms:
                    return build_notice_card(
                        "缺少标的代码",
                        "用法：`/quota seed 700.HK,AAPL.US`（登记本月外部已查过的标的）",
                        template="orange",
                    )
                added = self.state_db.seed_month_symbols(syms)
                notice = f"已补登 {added} 个标的到本月配额账本（输入 {len(syms)} 个）"
            rows = self.state_db.get_month_symbols()
            month = self.state_db.current_month_key()
            return build_quota_card(month, rows, self.quota_budget, notice=notice)

        if cmd in ("/doctor", "doctor", "体检"):
            if self.doctor_runner is None:
                return build_notice_card("体检服务未挂载", "当前模式未挂载系统体检服务。", template="orange")
            try:
                report = await self.doctor_runner()
                return build_doctor_card(report)
            except Exception as exc:
                return build_notice_card("系统体检失败", f"`{exc}`", template="red")

        if cmd in ("/sync", "sync", "同步"):
            if self.sync_runner is None:
                return build_notice_card("行情同步未挂载", "当前模式未挂载历史行情同步服务。", template="orange")
            valid_periods = {p.value for p in Period}
            symbols_arg: list[str] | None = None
            period_arg = Period.MIN_1.value
            days_arg = 15
            for token in args:
                tk = token.strip()
                if not tk:
                    continue
                low = tk.lower()
                if low in valid_periods:
                    period_arg = low
                elif low.rstrip("d").isdigit():
                    days_arg = max(1, min(int(low.rstrip("d")), 365))
                elif "." in tk or "," in tk:
                    parsed = [s.strip().upper() for s in tk.replace("，", ",").split(",") if s.strip()]
                    symbols_arg = [*(symbols_arg or []), *parsed]
                else:
                    return build_notice_card(
                        "同步参数格式错误",
                        "用法：`/sync`（同步观察池）、`/sync 700.HK,AAPL.US [1m|5m|15m|1h|day] [天数]`",
                        template="orange",
                    )
            try:
                summary = await self.sync_runner(
                    symbols=symbols_arg,
                    period=period_arg,
                    days=days_arg,
                )
                return build_sync_card(summary)
            except Exception as exc:
                return build_notice_card("行情同步失败", f"`{exc}`", template="red")

        if cmd in ("/backtest", "backtest", "回测"):
            if self.backtest_runner is None:
                return build_notice_card("回测引擎未挂载", "当前模式未挂载本地缓存回测引擎。", template="orange")
            if not args or args[0].strip().lower() in ("list", "strategies", "help", "列表"):
                strat_line = (
                    ", ".join(f"`{s}`" for s in self.available_strategies)
                    if self.available_strategies
                    else "`ema_cross`, `vwap_reversion`, `vpa_breakout`, `mfi_flow`, `rsi_reversion`, `orb_breakout`"
                )
                return build_notice_card(
                    "本地缓存回测用法",
                    f"用法：`/backtest <标的[,标的2]> [策略] [周期] [天数]`\n"
                    f"示例：`/backtest 700.HK ema_cross 1m 15` 或 `/backtest 700.HK,AAPL.US vwap_reversion 5m 30`\n"
                    f"可选策略：{strat_line}",
                    template="blue",
                )
            valid_periods = {p.value for p in Period}
            symbols_bt: list[str] = []
            strategy_arg = "ema_cross"
            period_arg = Period.MIN_1.value
            days_arg = 15
            for token in args:
                tk = token.strip()
                if not tk:
                    continue
                low = tk.lower()
                if "." in tk or "," in tk:
                    symbols_bt.extend(
                        s.strip().upper() for s in tk.replace("，", ",").split(",") if s.strip()
                    )
                elif low in valid_periods:
                    period_arg = low
                elif low.rstrip("d").isdigit():
                    days_arg = max(1, min(int(low.rstrip("d")), 365))
                else:
                    strategy_arg = low
            if not symbols_bt:
                return build_notice_card(
                    "缺少回测标的",
                    "请指定带市场后缀的标的代码，例如：`/backtest 700.HK ema_cross 1m 15`。",
                    template="orange",
                )
            try:
                summary = await self.backtest_runner(
                    symbols=symbols_bt,
                    strategy=strategy_arg,
                    period=period_arg,
                    days=days_arg,
                )
                return build_backtest_card(summary)
            except Exception as exc:
                return build_notice_card("回测运行失败", f"`{exc}`", template="red")

        if cmd in ("/catalog", "catalog", "目录", "搜索"):
            if not args:
                return build_notice_card(
                    "证券目录指令用法",
                    "用法：`/catalog <关键词或代码>`（本地零配额检索）、`/catalog search <关键词> [CN|HK|US]`、`/catalog sync [CN,HK,US]`（同步全市场目录）",
                    template="blue",
                )
            sub = args[0].strip().lower()
            if sub in ("sync", "同步"):
                if self.catalog_syncer is None:
                    return build_notice_card("目录同步未挂载", "当前模式不支持远程同步证券目录。", template="orange")
                markets_arg = args[1].strip().upper() if len(args) >= 2 else "CN,HK,US"
                try:
                    res = await self.catalog_syncer(markets=markets_arg)
                    return build_catalog_sync_card(res)
                except Exception as exc:
                    return build_notice_card("证券目录同步失败", f"`{exc}`", template="red")

            search_tokens = args[1:] if sub in ("search", "find", "查", "搜索") else args
            if not search_tokens:
                return build_notice_card(
                    "缺少检索关键词",
                    "用法：`/catalog search 腾讯` 或 `/catalog 工业富联`",
                    template="orange",
                )
            market_filter: str | None = None
            if len(search_tokens) >= 2 and search_tokens[-1].strip().upper() in ("CN", "HK", "US"):
                market_filter = search_tokens[-1].strip().upper()
                search_tokens = search_tokens[:-1]
            query_str = " ".join(search_tokens).strip()
            hits = self.state_db.search_symbol_catalog(query_str, market=market_filter, limit=15)
            return build_catalog_search_card(query_str, hits)

        if cmd in ("/notify-test", "notify-test", "/notify_test", "notify_test", "测试通知"):
            if self.notify_tester is None:
                return build_notice_card("通知测试未挂载", "当前模式未挂载通知测试服务。", template="orange")
            sym = args[0].strip().upper() if args else "600519.SH"
            try:
                res = await self.notify_tester(sym)
                outcomes = res.get("outcomes") or {}
                lines = [f"- `{k}`: {'✓ 成功' if v else '✗ 失败/跳过'}" for k, v in outcomes.items()]
                feishu_targets = res.get("feishu_targets") or {}
                if len(feishu_targets) > 1:
                    for rid, ok_t in feishu_targets.items():
                        lines.append(f"  - 飞书目标 `{rid}`: {'✓' if ok_t else '✗'}")
                if res.get("feishu_error"):
                    lines.append(f"- 飞书错误：`{res['feishu_error']}`")
                return build_notice_card(
                    f"测试信号已发送 · {res.get('symbol', sym)}",
                    "\n".join(lines) if lines else "已触发全通道测试通知。",
                    template="green" if not res.get("feishu_error") else "orange",
                    subtitle="终端日志 + macOS 通知 + 飞书交互卡片联调回执",
                )
            except Exception as exc:
                return build_notice_card("测试通知失败", f"`{exc}`", template="red")

        if cmd in ("/cache", "cache", "缓存"):
            rows = self.state_db.list_sync_coverage()
            mb = self.store.disk_usage_bytes() / (1024 * 1024)
            return build_cache_card(rows, mb)

        if cmd in ("/quote", "quote", "行情"):
            if not args:
                return build_notice_card(
                    "缺少标的代码",
                    "请提供标的代码，例如：`/quote 600519.SH`、`/quote 700.HK` 或 `/quote AAPL.US`。",
                    template="orange",
                )
            symbol = args[0].upper()
            if self.quote_fetcher is None:
                return build_notice_card("行情查询未挂载", "当前模式未连接 Longbridge 行情。", template="orange")
            try:
                snap = await self.quote_fetcher(symbol)
                if snap is None:
                    return build_notice_card("未找到标的", f"未查询到 `{symbol}` 的行情数据。", template="orange")
                return build_quote_card(snap)
            except Exception as exc:
                return build_notice_card("行情查询失败", f"查询 `{symbol}` 失败：`{exc}`", template="red")

        if cmd in ("/pause", "pause", "暂停"):
            if self.dispatcher is None:
                return build_notice_card("操作不可用", "当前未挂载信号分发器。", template="orange")
            self.dispatcher.paused = True
            return self._make_status_card()

        if cmd in ("/resume", "resume", "恢复"):
            if self.dispatcher is None:
                return build_notice_card("操作不可用", "当前未挂载信号分发器。", template="orange")
            self.dispatcher.paused = False
            return self._make_status_card()

        if cmd in ("/watch", "watch", "/watchlist", "watchlist", "观察池"):
            if self.watchlist_provider is None:
                return build_notice_card("观察池未挂载", "当前模式未挂载观察池管理服务。", template="orange")
            if not args:
                return build_watchlist_card(self.watchlist_provider())

            sub = args[0].strip().lower()
            if sub in ("list", "ls", "all", "列表"):
                if len(args) >= 2 and args[1].strip().lower() in ("hk", "us", "cn"):
                    mkt = Market(args[1].strip().upper())
                    return build_watchlist_card(
                        self.watchlist_provider(market=mkt),
                        notice=f"已筛选 {mkt.value} 市场观察池",
                    )
                return build_watchlist_card(self.watchlist_provider())

            if sub in ("hk", "us", "cn"):
                mkt = Market(sub.upper())
                return build_watchlist_card(
                    self.watchlist_provider(market=mkt),
                    notice=f"已筛选 {mkt.value} 市场观察池",
                )

            if sub in ("add", "添加", "+"):
                if self.watchlist_adder is None:
                    return build_notice_card("操作不可用", "当前模式不支持添加观察池标的。", template="orange")
                if len(args) < 2:
                    return build_notice_card(
                        "缺少标的代码",
                        "用法：`/watch add NVDA.US [英伟达]` 或 `/watch add 600519.SH`",
                        template="orange",
                    )
                sym = args[1].strip().upper()
                name = " ".join(args[2:]).strip() if len(args) >= 3 else ""
                try:
                    res = self.watchlist_adder(sym, name=name)
                    note = (
                        f"已添加 `{res['symbol']}`{' ' + res['name'] if res.get('name') else ''} 到 {res['market']} 观察池"
                        if res.get("added")
                        else f"`{res['symbol']}` 已在 {res['market']} 观察池中"
                    )
                    return build_watchlist_card(res, notice=note)
                except Exception as exc:
                    return build_notice_card("添加观察标的失败", f"`{exc}`", template="red")

            if sub in ("rm", "del", "delete", "remove", "删除", "移除", "-"):
                if self.watchlist_remover is None:
                    return build_notice_card("操作不可用", "当前模式不支持删除观察池标的。", template="orange")
                if len(args) < 2:
                    return build_notice_card(
                        "缺少标的代码",
                        "用法：`/watch rm 700.HK`",
                        template="orange",
                    )
                sym = args[1].strip().upper()
                try:
                    res = self.watchlist_remover(sym)
                    note = (
                        f"已从 {res['market']} 观察池移除 `{res['symbol']}`"
                        if res.get("removed")
                        else f"观察池中未找到 `{res['symbol']}`"
                    )
                    return build_watchlist_card(res, notice=note)
                except Exception as exc:
                    return build_notice_card("移除观察标的失败", f"`{exc}`", template="red")

            return build_notice_card(
                "观察池指令用法",
                "支持：`/watchlist`、`/watchlist list [HK|US|CN]`、`/watchlist HK|US|CN`、`/watchlist add <代码> [名称]`、`/watchlist rm <代码>`（兼容 `/watch` 简写）",
                template="orange",
            )

        if cmd in ("/ai", "ai", "模型"):
            if self.ai_status_provider is None:
                return build_notice_card("AI 配置未挂载", "当前模式未挂载 AI 服务。", template="orange")
            if not args:
                return build_ai_config_card(self.ai_status_provider())
            if self.ai_config_updater is None:
                return build_notice_card("操作不可用", "当前模式不支持修改 AI 配置。", template="orange")
            levels = {"low", "med", "medium", "high", "off"}
            first = args[0].strip()
            model_arg: str | None = None
            thinking_arg: str | None = None
            if len(args) == 1 and first.lower() in levels:
                thinking_arg = first.lower()
            else:
                model_arg = first
                if len(args) >= 2:
                    thinking_arg = args[1].strip().lower()
            try:
                updated_ai = self.ai_config_updater(model=model_arg, thinking_level=thinking_arg)
                return build_ai_config_card(updated_ai)
            except Exception as exc:
                return build_notice_card("AI 配置更新失败", f"`{exc}`", template="red")

        if cmd in ("/backup", "backup", "备份"):
            if self.backup_status_provider is None:
                return build_notice_card("云端备份未挂载", "当前模式未挂载 Google Drive 备份服务。", template="orange")
            if not args or args[0].strip().lower() in ("status", "状态"):
                include_remote = len(args) >= 2 and args[1].strip().lower() in ("remote", "full", "all")
                return build_backup_card(self.backup_status_provider(include_remote=include_remote))

            sub = args[0].strip().lower()
            if sub in ("run", "sync", "now", "立即", "同步"):
                if self.backup_runner is None:
                    return build_notice_card("操作不可用", "当前模式不支持触发备份。", template="orange")
                try:
                    res = self.backup_runner(source="feishu")
                    st = res.get("status") or self.backup_status_provider(include_remote=False)
                    note = str(res.get("message") or "已启动后台增量同步，完成后将推送结果卡片。")
                    return build_backup_card(st, notice=note)
                except Exception as exc:
                    return build_notice_card("启动云端备份失败", f"`{exc}`", template="red")

            if sub in ("schedule", "定时"):
                if self.backup_scheduler is None:
                    return build_notice_card("操作不可用", "当前模式不支持修改定时同步计划。", template="orange")
                if len(args) < 2:
                    return build_notice_card(
                        "定时同步用法",
                        "用法：`/backup schedule on [6]`（支持 1/2/4/6/12/24 小时）或 `/backup schedule off`",
                        template="orange",
                    )
                toggle = args[1].strip().lower()
                if toggle in ("on", "enable", "开启", "启用"):
                    hours = 6
                    if len(args) >= 3:
                        try:
                            hours = int(args[2].strip().rstrip("hH"))
                        except ValueError:
                            return build_notice_card("参数错误", f"无效小时间隔：`{args[2]}`（仅支持 1/2/4/6/12/24）", template="orange")
                    try:
                        self.backup_scheduler(enabled=True, interval_hours=hours)
                        st = self.backup_status_provider(include_remote=False)
                        return build_backup_card(st, notice=f"已开启每 {hours} 小时自动增量同步（macOS launchd 纯脚本 · 0 AI）")
                    except Exception as exc:
                        return build_notice_card("定时配置失败", f"`{exc}`", template="red")
                if toggle in ("off", "disable", "关闭", "停用"):
                    try:
                        self.backup_scheduler(enabled=False)
                        st = self.backup_status_provider(include_remote=False)
                        return build_backup_card(st, notice="已关闭自动定时同步")
                    except Exception as exc:
                        return build_notice_card("定时配置失败", f"`{exc}`", template="red")

            return build_notice_card(
                "云端备份指令用法",
                "支持：`/backup`、`/backup run`、`/backup schedule on [6]`、`/backup schedule off`",
                template="orange",
            )

        if text.startswith("/"):
            return build_notice_card(
                "未知指令",
                f"无法识别指令 `{cmd}`，发送 `/help` 查看支持的全部命令。",
                template="orange",
            )
        return None

    async def handle_card_action(
        self,
        value: dict[str, Any],
        operator_open_id: str = "",
    ) -> tuple[str, str, dict[str, Any] | None]:
        """Handle Card 2.0 callback button click.

        Returns `(toast_type, toast_message, optional_updated_card_dict)`.
        """
        if not self.is_authorized(operator_open_id):
            return ("warning", "未授权操作：你不在允许操作白名单内", None)

        action = str(value.get("action", ""))
        symbol = str(value.get("symbol", "")).upper()

        if action == "ack":
            return ("success", f"已确认 {symbol} 信号", None)

        if action == "mute_1h":
            if self.dispatcher and symbol:
                self.dispatcher.mute_symbol(symbol, seconds=3600)
                return ("info", f"已静默 {symbol} 信号推送 1 小时", None)
            return ("warning", "无法静默：未找到标的信息", None)

        if action == "toggle_pause":
            if self.dispatcher is None:
                return ("warning", "当前未挂载信号分发器", None)
            self.dispatcher.paused = not self.dispatcher.paused
            msg = "已暂停信号推送" if self.dispatcher.paused else "已恢复信号推送"
            return ("info", msg, self._make_status_card())

        if action == "refresh_status":
            return ("success", "状态已刷新", self._make_status_card())

        if action == "open_ai_config":
            if self.ai_status_provider is None:
                return ("warning", "当前未挂载 AI 配置服务", None)
            return ("info", "已切换至 AI 模型配置卡片", build_ai_config_card(self.ai_status_provider()))

        if action == "set_ai_config":
            if self.ai_config_updater is None:
                return ("warning", "当前不支持修改 AI 配置", None)
            try:
                updated_ai = self.ai_config_updater(
                    provider=value.get("provider"),
                    model=value.get("model"),
                    thinking_level=value.get("thinking_level"),
                )
                return (
                    "success",
                    f"AI 配置已热生效：{updated_ai['model']} ({updated_ai['thinking_level']})",
                    build_ai_config_card(updated_ai),
                )
            except Exception as exc:
                return ("error", f"更新失败: {exc}", None)

        if action == "refresh_quote" and symbol and self.quote_fetcher is not None:
            try:
                snap = await self.quote_fetcher(symbol)
                if snap is not None:
                    return ("success", f"已刷新 {symbol}", build_quote_card(snap))
            except Exception as exc:
                return ("error", f"刷新失败: {exc}", None)

        if action == "backup_refresh":
            if self.backup_status_provider is None:
                return ("warning", "当前未挂载云端备份服务", None)
            return ("success", "备份状态已刷新", build_backup_card(self.backup_status_provider(include_remote=False)))

        if action == "backup_run":
            if self.backup_runner is None or self.backup_status_provider is None:
                return ("warning", "当前未挂载云端备份服务", None)
            try:
                res = self.backup_runner(source="feishu")
                st = res.get("status") or self.backup_status_provider(include_remote=False)
                msg = str(res.get("message") or "已启动后台增量同步")
                return ("info" if res.get("already_running") else "success", msg, build_backup_card(st, notice=msg))
            except Exception as exc:
                return ("error", f"启动备份失败: {exc}", None)

        if action == "backup_toggle_schedule":
            if self.backup_scheduler is None or self.backup_status_provider is None:
                return ("warning", "当前未挂载定时备份调度器", None)
            try:
                cur = self.backup_status_provider(include_remote=False)
                sched = cur.get("schedule") or {}
                was_enabled = bool(sched.get("enabled", False))
                hours = int(sched.get("interval_hours", 6) or 6)
                self.backup_scheduler(enabled=not was_enabled, interval_hours=hours)
                updated = self.backup_status_provider(include_remote=False)
                msg = "已关闭定时增量同步" if was_enabled else f"已开启每 {hours} 小时自动增量同步"
                return ("success", msg, build_backup_card(updated, notice=msg))
            except Exception as exc:
                return ("error", f"修改定时失败: {exc}", None)

        return ("info", "已收到操作", None)


class LarkWsBot:
    """Runs Feishu's official `lark.ws.Client` in an isolated background thread.

    - Isolates `lark_oapi.ws.client.loop` so it coexists cleanly with Cairn's main asyncio loop.
    - Registers a no-op handler for `im.message.message_read_v1` to suppress noisy SDK errors.
    - Gracefully disconnects WebSocket tasks on shutdown to prevent exit tracebacks.
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        notifier: LarkAppNotifier,
        router: LarkCommandRouter,
        *,
        domain: str = "feishu",
        main_loop: asyncio.AbstractEventLoop | None = None,
        console: Console | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.notifier = notifier
        self.router = router
        self.domain_url = resolve_lark_domain(domain)
        self.main_loop = main_loop
        self.console = console or Console()

        self._seen_msg_ids: deque[str] = deque(maxlen=500)
        self._thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_client: Any | None = None
        self._stopping: bool = False

    def _run_coro(self, coro: Any, *, timeout: float = 15.0) -> Any:
        if self.main_loop is not None and self.main_loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro, self.main_loop)
            return fut.result(timeout=timeout)
        return asyncio.run(coro)

    def _handle_im_message_worker(
        self,
        *,
        msg_id: str,
        text: str,
        sender_open_id: str,
        chat_id: str,
    ) -> None:
        try:
            card = self._run_coro(
                self.router.handle_text_command(
                    text,
                    sender_open_id=sender_open_id,
                    chat_id=chat_id,
                ),
                timeout=90.0,
            )
            if card and msg_id:
                ok = self.notifier.reply_card_sync(msg_id, card)
                status = "[green]已回复卡片[/green]" if ok else f"[red]回复失败: {self.notifier.last_error}[/red]"
                self.console.print(
                    f"[cyan][飞书WS][/cyan] 收到指令 `{text.strip()[:40]}` (open_id={sender_open_id}) → {status}"
                )
        except Exception as exc:
            self.console.print(f"[yellow]飞书 WS 消息处理异常: {exc}[/yellow]")

    def _on_im_message(self, data: Any) -> None:
        try:
            event = data.event
            msg = event.message
            msg_id = str(getattr(msg, "message_id", "") or "")
            if msg_id and msg_id in self._seen_msg_ids:
                return
            if msg_id:
                self._seen_msg_ids.append(msg_id)

            if str(getattr(msg, "message_type", "")) != "text":
                return

            content_raw = str(getattr(msg, "content", "{}") or "{}")
            parsed = json.loads(content_raw)
            text = str(parsed.get("text", "") or "")
            sender_open_id = str(getattr(getattr(event.sender, "sender_id", None), "open_id", "") or "")
            chat_id = str(getattr(msg, "chat_id", "") or "")

            # Run command execution off the WS event-loop thread so slow commands
            # (/sync, /doctor, /catalog sync) never stall WS heartbeats or ACKs.
            threading.Thread(
                target=self._handle_im_message_worker,
                kwargs={
                    "msg_id": msg_id,
                    "text": text,
                    "sender_open_id": sender_open_id,
                    "chat_id": chat_id,
                },
                name="cairn-lark-cmd",
                daemon=True,
            ).start()
        except Exception as exc:
            self.console.print(f"[yellow]飞书 WS 消息解析异常: {exc}[/yellow]")

    def _on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        try:
            event = data.event
            action = getattr(event, "action", None)
            val = getattr(action, "value", None) or {}
            op_id = str(getattr(getattr(event, "operator", None), "open_id", "") or "")
            toast_type, toast_msg, updated_card = self._run_coro(
                self.router.handle_card_action(val, operator_open_id=op_id)
            )
            resp = P2CardActionTriggerResponse()
            toast = CallBackToast()
            toast.type = toast_type
            toast.content = toast_msg
            resp.toast = toast
            if updated_card is not None:
                cb_card = CallBackCard()
                cb_card.type = "raw"
                cb_card.data = updated_card
                resp.card = cb_card
            return resp
        except Exception as exc:
            resp = P2CardActionTriggerResponse()
            toast = CallBackToast()
            toast.type = "error"
            toast.content = f"操作失败: {exc}"
            resp.toast = toast
            return resp

    def start_in_background(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False

        def _worker() -> None:
            import lark_oapi.ws.client as ws_mod

            ws_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(ws_loop)
            ws_mod.loop = ws_loop
            self._ws_loop = ws_loop

            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self._on_im_message)
                .register_p2_im_message_message_read_v1(lambda _d: None)
                .register_p2_card_action_trigger(self._on_card_action)
                .build()
            )
            ws_client = lark.ws.Client(
                self.app_id,
                self.app_secret,
                event_handler=handler,
                log_level=lark.LogLevel.WARNING,
                domain=self.domain_url,
                auto_reconnect=True,
            )
            self._ws_client = ws_client
            try:
                ws_client.start()
            except Exception as exc:
                if not self._stopping:
                    self.console.print(f"[bold yellow]⚠ 飞书 WebSocket 长连接停止: {exc}[/bold yellow]")

        self._thread = threading.Thread(target=_worker, name="cairn-lark-ws", daemon=True)
        self._thread.start()
        self.console.print(
            f"[bold green]✓ 飞书 WebSocket 长连接已启动[/bold green] (app_id={self.app_id[:10]}... · 无需公网IP，Card 2.0 双向交互)"
        )

    def stop(self) -> None:
        self._stopping = True
        ws_loop = self._ws_loop
        ws_client = self._ws_client
        if ws_loop is None or not ws_loop.is_running():
            return

        async def _graceful_close() -> None:
            if ws_client is not None:
                ws_client._auto_reconnect = False
                try:
                    await ws_client._disconnect()
                except Exception:
                    pass
            current = asyncio.current_task()
            for t in asyncio.all_tasks(ws_loop):
                if t is not current and not t.done():
                    t.cancel()
            ws_loop.stop()

        try:
            asyncio.run_coroutine_threadsafe(_graceful_close(), ws_loop)
        except Exception:
            try:
                ws_loop.call_soon_threadsafe(ws_loop.stop)
            except Exception:
                pass


__all__ = [
    "CAIRN_SLASH_COMMANDS",
    "FeishuTarget",
    "LarkAppNotifier",
    "LarkCommandRouter",
    "LarkSlashCommandManager",
    "LarkWsBot",
    "QuoteSnapshot",
    "SlashCommandSpec",
    "SlashCommandSyncReport",
    "build_signal_card",
    "infer_receive_id_type",
    "merge_feishu_targets",
    "parse_receive_ids",
]
