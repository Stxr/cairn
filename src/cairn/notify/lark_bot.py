"""Native Feishu/Lark Self-Built App integration via official `lark-oapi` SDK.

Architecture (same dual-channel pattern as lark-cli / botmux):
- Outbound (Cairn -> Feishu): Official OpenAPI `POST /open-apis/im/v1/messages`
  via `lark.Client` (`App ID` + `App Secret` auto-managed `tenant_access_token`).
  Supports direct messages (`ou_xxx`), group chats (`oc_xxx`), interactive cards
  with action buttons, and idempotent `uuid` keys.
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
from collections.abc import Awaitable, Callable
from typing import Any
from zoneinfo import ZoneInfo

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from rich.console import Console

from cairn.core.models import Market, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.dispatcher import BaseNotifier, SignalDispatcher

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
MENTION_RE = re.compile(r"@_user_\d+\s*")


def resolve_lark_domain(domain_name: str) -> str:
    return lark.LARK_DOMAIN if domain_name.strip().lower() == "lark" else lark.FEISHU_DOMAIN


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


def build_signal_card(signal: Signal) -> dict[str, Any]:
    """Build Feishu interactive card payload with action buttons (ack / mute_1h)."""
    local_time = signal.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
    template = "green" if signal.side == SignalSide.BUY else "red"
    side_label = "买入信号 BUY" if signal.side == SignalSide.BUY else "卖出信号 SELL"
    exec_note = "仅信号推送（A股锁定只读）" if signal.market == Market.CN else "信号提醒"
    ind_lines = "\n".join(f"- **{k}**: `{v}`" for k, v in signal.indicators.items()) or "- 无"

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": f"[Cairn] {side_label} · {signal.symbol} ({signal.market.value})",
            },
        },
        "elements": [
            {
                "tag": "markdown",
                "content": (
                    f"**触发价格**: `{signal.price:.4f}`  |  **周期**: `{signal.period.value}`\n"
                    f"**策略**: `{signal.strategy}`  |  **模式**: {exec_note}\n"
                    f"**K线时间**: `{local_time}`\n"
                    f"**触发原因**: {signal.reason}\n\n"
                    f"**指标快照**:\n{ind_lines}"
                ),
            },
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "已知悉"},
                        "type": "primary",
                        "value": {
                            "action": "ack",
                            "symbol": signal.symbol,
                            "signal_id": signal.signal_id,
                        },
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"静默 {signal.symbol} 1小时"},
                        "type": "default",
                        "value": {
                            "action": "mute_1h",
                            "symbol": signal.symbol,
                            "signal_id": signal.signal_id,
                        },
                    },
                ],
            },
        ],
    }


class LarkAppNotifier(BaseNotifier):
    """Outbound Feishu notifier using official `lark-oapi` Self-Built App OpenAPI."""

    name = "feishu_app"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        receive_id: str,
        receive_id_type: str = "auto",
        domain: str = "feishu",
        client: Any | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.receive_id = receive_id.strip()
        self.receive_id_type = infer_receive_id_type(self.receive_id, receive_id_type)
        self.domain_url = resolve_lark_domain(domain)
        self.last_error: str = ""
        self._client = client or (
            lark.Client.builder()
            .app_id(self.app_id)
            .app_secret(self.app_secret)
            .domain(self.domain_url)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    async def send(self, signal: Signal) -> bool:
        if not (self.app_id and self.app_secret and self.receive_id):
            self.last_error = "Missing app_id, app_secret, or receive_id"
            return False
        card_json = json.dumps(build_signal_card(signal), ensure_ascii=False)
        idem_uuid = hashlib.md5(signal.signal_id.encode("utf-8")).hexdigest()
        return await self.send_raw(
            receive_id=self.receive_id,
            msg_type="interactive",
            content=card_json,
            receive_id_type=self.receive_id_type,
            idem_uuid=idem_uuid,
        )

    async def send_raw(
        self,
        *,
        receive_id: str,
        msg_type: str,
        content: str,
        receive_id_type: str = "auto",
        idem_uuid: str | None = None,
    ) -> bool:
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
        resp = await self._client.im.v1.message.acreate(req)
        if resp.success():
            self.last_error = ""
            return True
        self.last_error = f"code={resp.code}, msg={resp.msg}"
        return False

    async def send_text(self, receive_id: str, text: str, receive_id_type: str = "auto") -> bool:
        content = json.dumps({"text": text}, ensure_ascii=False)
        return await self.send_raw(
            receive_id=receive_id,
            msg_type="text",
            content=content,
            receive_id_type=receive_id_type,
        )

    def reply_text_sync(self, message_id: str, text: str) -> bool:
        """Synchronous reply helper called from the Feishu WebSocket handler thread."""
        content = json.dumps({"text": text}, ensure_ascii=False)
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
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
    """Pure command & card-action router for inbound Feishu WebSocket events."""

    def __init__(
        self,
        state_db: StateDatabase,
        store: MarketDataStore,
        quota_budget: int,
        execution_mode: str = "signal_only",
        dispatcher: SignalDispatcher | None = None,
        allowed_open_ids: set[str] | None = None,
        quote_fetcher: Callable[[str], Awaitable[str]] | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.state_db = state_db
        self.store = store
        self.quota_budget = quota_budget
        self.execution_mode = execution_mode
        self.dispatcher = dispatcher
        self.allowed_open_ids = {x.strip() for x in (allowed_open_ids or set()) if x.strip()}
        self.quote_fetcher = quote_fetcher
        self.status_provider = status_provider

    def is_authorized(self, open_id: str) -> bool:
        if not self.allowed_open_ids:
            return True
        return open_id.strip() in self.allowed_open_ids

    @staticmethod
    def clean_command_text(raw_text: str) -> str:
        # Remove group @bot placeholders like "@_user_1 "
        cleaned = MENTION_RE.sub("", raw_text).strip()
        return cleaned

    async def handle_text_command(
        self,
        raw_text: str,
        *,
        sender_open_id: str = "",
        chat_id: str = "",
    ) -> str | None:
        text = self.clean_command_text(raw_text)
        if not text:
            return None

        parts = text.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/ping", "ping"):
            return (
                "Cairn Pong! 飞书 WebSocket 长连接在线。\n"
                f"你的 open_id: {sender_open_id or '-'}\n"
                f"当前 chat_id: {chat_id or '-'}\n"
                "提示：将上述 open_id 或 chat_id 填入 .env 的 CAIRN_FEISHU_RECEIVE_ID 即可接收实时交易信号卡片。"
            )

        if not self.is_authorized(sender_open_id):
            return f"未授权操作：open_id ({sender_open_id}) 不在 CAIRN_FEISHU_ALLOWED_OPEN_IDS 白名单内。"

        if cmd in ("/help", "help", "帮助"):
            return (
                "Cairn（叠石量化）飞书指令列表：\n"
                "• /ping — 连通测试并显示你的 open_id / chat_id\n"
                "• /status 或 状态 — 查看运行模式、缓存体积与配额\n"
                "• /quota 或 配额 — 查看本月免费独立标的配额账本\n"
                "• /cache 或 缓存 — 查看本地 Parquet 分钟线缓存清单\n"
                "• /quote <标的> 或 行情 <标的> — 查询三地实时快照（如 /quote 600519.SH）\n"
                "• /pause — 暂停信号推送\n"
                "• /resume — 恢复信号推送"
            )

        if cmd in ("/status", "status", "状态"):
            used = len(self.state_db.get_month_symbols())
            mb = self.store.disk_usage_bytes() / (1024 * 1024)
            paused = self.dispatcher.paused if self.dispatcher else False
            extra = self.status_provider() if self.status_provider else {}
            lines = [
                f"Cairn 运行状态 | 模式: {self.execution_mode} | 信号推送: {'已暂停' if paused else '运行中'}",
                f"本月配额: {used}/{self.quota_budget} 只 | 本地缓存: {mb:.2f} MB",
            ]
            if extra:
                lines.append(
                    f"监控标的数: {extra.get('subscribed_count', 0)} | 已收 Confirmed Bar: {extra.get('bars_received', 0)}"
                )
            return "\n".join(lines)

        if cmd in ("/quota", "quota", "配额"):
            rows = self.state_db.get_month_symbols()
            month = self.state_db.current_month_key()
            syms = ", ".join(r["symbol"] for r in rows[:25]) or "暂无"
            if len(rows) > 25:
                syms += f" ... 等 {len(rows)} 只"
            return f"月度独立标的配额 ({month}): {len(rows)} / {self.quota_budget}\n已查标的: {syms}"

        if cmd in ("/cache", "cache", "缓存"):
            rows = self.state_db.list_sync_coverage()
            mb = self.store.disk_usage_bytes() / (1024 * 1024)
            if not rows:
                return "本地分钟线缓存为空，请先运行 `uv run cairn sync`。"
            lines = [f"本地 Parquet 分钟线缓存（总占用 {mb:.2f} MB）："]
            for r in rows[:20]:
                lines.append(
                    f"• {r['symbol']} ({r['period']}/{r['session']}): {int(r['bar_count']):,} 根 "
                    f"[{(r['earliest_ts'] or '-')[:10]} ~ {(r['latest_ts'] or '-')[:10]}]"
                )
            return "\n".join(lines)

        if cmd in ("/quote", "quote", "行情"):
            if not args:
                return "请提供标的代码，例如：/quote 600519.SH 或 /quote AAPL.US"
            symbol = args[0].upper()
            if self.quote_fetcher is None:
                return "当前模式未挂载行情查询器。"
            try:
                return await self.quote_fetcher(symbol)
            except Exception as exc:
                return f"查询 {symbol} 行情失败: {exc}"

        if cmd in ("/pause", "pause", "暂停"):
            if self.dispatcher is None:
                return "当前未挂载信号分发器。"
            self.dispatcher.paused = True
            return "已暂停 Cairn 信号推送（本地 K 线缓存继续记录，发送 /resume 恢复推送）。"

        if cmd in ("/resume", "resume", "恢复"):
            if self.dispatcher is None:
                return "当前未挂载信号分发器。"
            self.dispatcher.paused = False
            return "已恢复 Cairn 信号推送。"

        # Only reply to unknown slash commands; ignore casual group chat chatter
        if text.startswith("/"):
            return f"未知指令 `{cmd}`，发送 /help 查看可用命令。"
        return None

    def handle_card_action(self, value: dict[str, Any], operator_open_id: str = "") -> tuple[str, str]:
        """Handle interactive signal card button click. Returns (toast_type, toast_message)."""
        if not self.is_authorized(operator_open_id):
            return ("warning", "未授权操作：你不在允许操作白名单内")

        action = str(value.get("action", ""))
        symbol = str(value.get("symbol", "")).upper()
        if action == "ack":
            return ("success", f"已确认 {symbol} 信号")
        if action == "mute_1h":
            if self.dispatcher and symbol:
                self.dispatcher.mute_symbol(symbol, seconds=3600)
                return ("info", f"已静默 {symbol} 信号推送 1 小时")
            return ("warning", "无法静默：未找到标的信息")
        return ("info", "已收到操作")


class LarkWsBot:
    """Runs Feishu's official `lark.ws.Client` in an isolated background thread.

    Safely isolates `lark_oapi.ws.client.loop` so it coexists cleanly with Cairn's
    main `asyncio` event loop running Longbridge `QuoteHub`.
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

            coro = self.router.handle_text_command(
                text,
                sender_open_id=sender_open_id,
                chat_id=chat_id,
            )
            if self.main_loop is not None and self.main_loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(coro, self.main_loop)
                reply = fut.result(timeout=15.0)
            else:
                reply = asyncio.run(coro)

            if reply and msg_id:
                self.notifier.reply_text_sync(msg_id, reply)
        except Exception as exc:
            self.console.print(f"[yellow]飞书 WS 消息处理异常: {exc}[/yellow]")

    def _on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        try:
            event = data.event
            action = getattr(event, "action", None)
            val = getattr(action, "value", None) or {}
            op_id = str(getattr(getattr(event, "operator", None), "open_id", "") or "")
            toast_type, toast_msg = self.router.handle_card_action(val, operator_open_id=op_id)
            resp = P2CardActionTriggerResponse()
            toast = CallBackToast()
            toast.type = toast_type
            toast.content = toast_msg
            resp.toast = toast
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

        def _worker() -> None:
            import lark_oapi.ws.client as ws_mod

            ws_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(ws_loop)
            ws_mod.loop = ws_loop
            self._ws_loop = ws_loop

            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(self._on_im_message)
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
            try:
                ws_client.start()
            except Exception as exc:
                self.console.print(f"[bold yellow]⚠ 飞书 WebSocket 长连接停止: {exc}[/bold yellow]")

        self._thread = threading.Thread(target=_worker, name="cairn-lark-ws", daemon=True)
        self._thread.start()
        self.console.print(
            f"[bold green]✓ 飞书 WebSocket 长连接已启动[/bold green] (app_id={self.app_id[:10]}... · 无需公网IP，支持双向指令与卡片回调)"
        )

    def stop(self) -> None:
        if self._ws_loop is not None and self._ws_loop.is_running():
            try:
                self._ws_loop.call_soon_threadsafe(self._ws_loop.stop)
            except Exception:
                pass
