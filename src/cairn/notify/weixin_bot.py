"""Native Tencent Weixin (iLink Bot HTTP JSON protocol) notifier, QR login flow, and long-poll bot.

Zero external OpenClaw / Node.js runtime dependency — communicates directly with
Tencent's official iLink Bot HTTP JSON gateway via `httpx`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import httpx

from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.notify.dispatcher import BaseNotifier

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_WEIXIN_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_WEIXIN_BOT_TYPE = "3"
ILINK_APP_ID = "bot"
# Encoded as 0x00MMNNPP matching protocol 2.4.10 -> (2<<16)|(4<<8)|10 = 132106
ILINK_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)
CHANNEL_VERSION = "2.4.10"
BOT_AGENT = "Cairn/0.1.0"

MESSAGE_TYPE_USER = 1
MESSAGE_TYPE_BOT = 2
MESSAGE_ITEM_TEXT = 1
MESSAGE_STATE_FINISH = 2

SESSION_EXPIRED_ERRCODE = -14


def _mask_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***" + s[-2:]
    return s[:4] + "***" + s[-4:]


def _random_wechat_uin() -> str:
    val = int.from_bytes(secrets.token_bytes(4), "big")
    return base64.b64encode(str(val).encode("utf-8")).decode("ascii")


def _build_base_info() -> dict[str, str]:
    return {
        "channel_version": CHANNEL_VERSION,
        "bot_agent": BOT_AGENT,
    }


def _common_headers() -> dict[str, str]:
    return {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_CLIENT_VERSION,
    }


def _post_headers(token: str = "") -> dict[str, str]:
    hdrs = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _random_wechat_uin(),
        **_common_headers(),
    }
    if token.strip():
        hdrs["Authorization"] = f"Bearer {token.strip()}"
    return hdrs


def _join_endpoint(base_url: str, endpoint: str) -> str:
    norm = base_url.strip() or DEFAULT_WEIXIN_BASE_URL
    if not norm.endswith("/"):
        norm += "/"
    return urljoin(norm, endpoint.lstrip("/"))


_STRATEGY_LABELS: dict[str, str] = {
    "macro_all_weather": "五维宏观全天候打分卡",
    "us_macro_all_weather": "美股五维宏观全天候",
    "etf_flow_regime": "300ETF 宏观资金流双引擎",
    "cross_asset_rotation": "跨资产 ETF 抗溢价动量轮动",
    "ema_cross": "EMA 双均线交叉",
    "rsi_reversion": "RSI + 布林带均值回归",
    "orb_breakout": "ORB 开盘区间突破",
    "cairn_self_test": "多通道联调测试",
}

_INDICATOR_LABELS: dict[str, tuple[str, str]] = {
    "score": ("亮灯评分", ""),
    "erp_pct": ("股债性价比 ERP", "%"),
    "ERP_PCT": ("股债性价比 ERP", "%"),
    "m1_accel_3m": ("M1 3个月加速", "%"),
    "M1_ACCEL_3M": ("M1 3个月加速", "%"),
    "credit_impulse": ("社融信用脉冲", "%"),
    "CREDIT_IMPULSE": ("社融信用脉冲", "%"),
    "cpi_ppi_scissors": ("CPI-PPI 剪刀差", "%"),
    "CPI_PPI_SCISSORS": ("CPI-PPI 剪刀差", "%"),
    "SMA_60": ("60日均线 SMA60", ""),
    "ema_9": ("EMA 9", ""),
    "ema_21": ("EMA 21", ""),
    "vol_ratio": ("量比", "x"),
}


def format_weight_bar(weight_pct: float) -> str:
    """Render a compact 5-slot visual bar for 0~100% target weight."""
    clamped = max(0.0, min(100.0, float(weight_pct)))
    filled = int(round(clamped / 20.0))
    return "🟩" * filled + "⬜" * (5 - filled)


def _format_ind_value(val: Any, suffix: str) -> str:
    if isinstance(val, (int, float)):
        return f"`{val}{suffix}`"
    return f"`{val}`"


def format_signal_weixin_text(signal: Signal, *, symbol_name: str = "") -> str:
    """Format a Cairn `Signal` into a clean, card-like Weixin-compatible Markdown alert.

    Uses only syntax natively supported by Tencent Weixin iLink clients
    (H3 headings, bold, inline code, blockquotes, tables, horizontal rules, bullet lists).
    """
    local_time = signal.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    is_buy = signal.side == SignalSide.BUY
    side_title = "🟢 买入 / 加仓信号" if is_buy else "🔴 卖出 / 减仓信号"
    sym_display = f"{signal.symbol} {symbol_name.strip()}" if symbol_name.strip() else signal.symbol
    strat_label = _STRATEGY_LABELS.get(signal.strategy, signal.strategy)

    if signal.period == Period.DAY:
        action_quote = (
            "> 📅 **日线 (D1) 收盘触发** · 建议下一个交易日开盘"
            + ("买入 / 加仓" if is_buy else "卖出 / 减仓")
        )
    else:
        action_quote = f"> ⏱ **周期 `{signal.period.value}` 实时触发** · 请结合盘面及时确认"

    rows = [
        f"| 标的 | `{sym_display}` ({signal.market.value}) |",
        f"| 参考价 | **`{signal.price:.4f}`** |",
    ]
    if signal.target_weight is not None:
        w_pct = round(signal.target_weight * 100.0, 1)
        rows.append(f"| 目标仓位 | {format_weight_bar(w_pct)} **`{w_pct:.0f}%`** |")
    rows.append(f"| 策略 | {strat_label} |")

    lines = [
        f"### {side_title} · {signal.symbol}",
        "",
        action_quote,
        "",
        "| 项目 | 内容 |",
        "| :--- | :--- |",
        *rows,
        "",
        "**触发说明**",
        f"- {signal.reason}",
    ]

    ind_lines: list[str] = []
    for k, v in signal.indicators.items():
        if k in ("target_weight", "TARGET_WEIGHT_PCT"):
            continue
        label, suffix = _INDICATOR_LABELS.get(k, (k, ""))
        ind_lines.append(f"- {label}：{_format_ind_value(v, suffix)}")
    if ind_lines:
        lines.extend(["", "**指标快照**", *ind_lines[:6]])

    mode_note = "A股锁定只读 · 仅信号提醒" if signal.market == Market.CN else "信号提醒"
    lines.extend(["", "---", f"Cairn 叠石量化 · `{local_time} CST` · {mode_note}"])
    return "\n".join(lines)


@dataclass
class WeixinAccountState:
    """Persisted local Weixin iLink bot credentials & session cursors (never logged)."""

    token: str = ""
    bot_id: str = ""
    base_url: str = DEFAULT_WEIXIN_BASE_URL
    user_id: str = ""
    context_token: str = ""
    sync_buf: str = ""
    connected_at: str = ""
    last_inbound_at: str = ""

    @property
    def is_connected(self) -> bool:
        return bool(self.token.strip() and self.user_id.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "bot_id": self.bot_id,
            "base_url": self.base_url or DEFAULT_WEIXIN_BASE_URL,
            "user_id": self.user_id,
            "context_token": self.context_token,
            "sync_buf": self.sync_buf,
            "connected_at": self.connected_at,
            "last_inbound_at": self.last_inbound_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WeixinAccountState:
        return cls(
            token=str(data.get("token") or ""),
            bot_id=str(data.get("bot_id") or ""),
            base_url=str(data.get("base_url") or DEFAULT_WEIXIN_BASE_URL),
            user_id=str(data.get("user_id") or ""),
            context_token=str(data.get("context_token") or ""),
            sync_buf=str(data.get("sync_buf") or ""),
            connected_at=str(data.get("connected_at") or ""),
            last_inbound_at=str(data.get("last_inbound_at") or ""),
        )


def load_weixin_account(path: Path) -> WeixinAccountState:
    if not path.exists():
        return WeixinAccountState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return WeixinAccountState.from_dict(raw)
    except Exception:
        pass
    return WeixinAccountState()


def save_weixin_account(path: Path, state: WeixinAccountState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class WeixinIlinkClient:
    """Thin async HTTP client for Tencent Weixin iLink Bot JSON endpoints."""

    def __init__(self, *, default_base_url: str = DEFAULT_WEIXIN_BASE_URL) -> None:
        self.default_base_url = default_base_url.strip() or DEFAULT_WEIXIN_BASE_URL

    async def fetch_qr_code(
        self,
        *,
        bot_type: str = DEFAULT_WEIXIN_BOT_TYPE,
        local_tokens: list[str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        url = _join_endpoint(
            self.default_base_url,
            f"ilink/bot/get_bot_qrcode?bot_type={quote(bot_type)}",
        )
        payload = {"local_token_list": [t for t in (local_tokens or []) if t.strip()][:10]}
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=_post_headers(), json=payload)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not data.get("qrcode"):
                raise RuntimeError(f"微信二维码接口返回异常: {resp.text[:200]}")
            return data

    async def poll_qr_status(
        self,
        *,
        qrcode: str,
        base_url: str | None = None,
        verify_code: str | None = None,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        endpoint = f"ilink/bot/get_qrcode_status?qrcode={quote(qrcode)}"
        if verify_code and verify_code.strip():
            endpoint += f"&verify_code={quote(verify_code.strip())}"
        url = _join_endpoint(base_url or self.default_base_url, endpoint)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, headers=_common_headers())
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else {"status": "wait"}
        except (httpx.TimeoutException, httpx.ReadTimeout):
            return {"status": "wait"}

    async def get_updates(
        self,
        *,
        base_url: str,
        token: str,
        sync_buf: str = "",
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        url = _join_endpoint(base_url, "ilink/bot/getupdates")
        payload = {
            "get_updates_buf": sync_buf,
            "base_info": _build_base_info(),
        }
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=_post_headers(token), json=payload)
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else {"ret": 0, "msgs": [], "get_updates_buf": sync_buf}
        except (httpx.TimeoutException, httpx.ReadTimeout):
            return {"ret": 0, "msgs": [], "get_updates_buf": sync_buf}

    async def send_text(
        self,
        *,
        base_url: str,
        token: str,
        to_user_id: str,
        text: str,
        context_token: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        url = _join_endpoint(base_url, "ilink/bot/sendmessage")
        msg: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id.strip(),
            "client_id": f"cairn-weixin-{uuid.uuid4().hex[:16]}",
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": [{"type": MESSAGE_ITEM_TEXT, "text_item": {"text": text}}],
        }
        if context_token and context_token.strip():
            msg["context_token"] = context_token.strip()
        payload = {
            "msg": msg,
            "base_info": _build_base_info(),
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=_post_headers(token), json=payload)
            resp.raise_for_status()
            data = resp.json() if resp.text.strip() else {"ret": 0}
            if isinstance(data, dict) and data.get("ret", 0) not in (0, None):
                raise RuntimeError(
                    f"sendmessage ret={data.get('ret')} errcode={data.get('errcode')} errmsg={data.get('errmsg', '')}"
                )
            return data if isinstance(data, dict) else {"ret": 0}


class WeixinNotifier(BaseNotifier):
    """Direct Weixin iLink notifier — reads persisted account state dynamically on each send."""

    name = "weixin"

    def __init__(
        self,
        account_path: Path,
        *,
        client: WeixinIlinkClient | None = None,
        symbol_name_resolver: Callable[[str], str] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.account_path = account_path
        self.client = client or WeixinIlinkClient()
        self._symbol_name_resolver = symbol_name_resolver
        self.timeout = timeout
        self.last_error: str | None = None

    async def send_text_message(self, text: str, *, to_user_id: str | None = None) -> bool:
        self.last_error = None
        state = load_weixin_account(self.account_path)
        target = (to_user_id or state.user_id).strip()
        if not state.token.strip() or not target:
            self.last_error = "微信通道尚未扫码绑定（请前往 Web「系统与连接」或执行 `cairn weixin login` 扫码）"
            return False
        try:
            await self.client.send_text(
                base_url=state.base_url or DEFAULT_WEIXIN_BASE_URL,
                token=state.token,
                to_user_id=target,
                text=text,
                context_token=state.context_token or None,
                timeout=self.timeout,
            )
            return True
        except Exception as exc:
            self.last_error = str(exc)
            return False

    async def send(self, signal: Signal) -> bool:
        sym_name = ""
        if self._symbol_name_resolver is not None:
            try:
                sym_name = self._symbol_name_resolver(signal.symbol) or ""
            except Exception:
                sym_name = ""
        return await self.send_text_message(format_signal_weixin_text(signal, symbol_name=sym_name))


@dataclass
class WeixinQrFlowState:
    status: str = "idle"
    qrcode_url: str | None = None
    message: str = ""
    error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    needs_verify_code: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "qrcode_url": self.qrcode_url,
            "message": self.message,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "needs_verify_code": self.needs_verify_code,
        }


WeixinTextHandler = Callable[[str, str], Awaitable[str | None]]


def extract_inbound_text(msg: dict[str, Any]) -> str:
    """Extract user text content from an iLink `getupdates` message payload."""
    if not isinstance(msg, dict):
        return ""
    if msg.get("message_type") not in (None, MESSAGE_TYPE_USER):
        return ""
    items = msg.get("item_list") or []
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == MESSAGE_ITEM_TEXT:
            txt = (item.get("text_item") or {}).get("text")
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
    return "\n".join(parts).strip()


class WeixinBotManager:
    """Manages Weixin iLink QR login flow and background long-poll message loop."""

    def __init__(
        self,
        account_path: Path,
        *,
        base_url: str = DEFAULT_WEIXIN_BASE_URL,
        bot_type: str = DEFAULT_WEIXIN_BOT_TYPE,
        client: WeixinIlinkClient | None = None,
        on_event: Callable[[str, str], None] | None = None,
        text_handler: WeixinTextHandler | None = None,
    ) -> None:
        self.account_path = account_path
        self.base_url = base_url.strip() or DEFAULT_WEIXIN_BASE_URL
        self.bot_type = bot_type.strip() or DEFAULT_WEIXIN_BOT_TYPE
        self.client = client or WeixinIlinkClient(default_base_url=self.base_url)
        self._on_event = on_event

        self._qr_lock = asyncio.Lock()
        self._qr_state = WeixinQrFlowState()
        self._qr_task: asyncio.Task[None] | None = None
        self._pending_verify_code: str | None = None
        self._verify_event = asyncio.Event()

        self._poll_lock = asyncio.Lock()
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_stop = asyncio.Event()
        self._poll_error: str | None = None
        self._messages_received: int = 0
        self._text_handler: WeixinTextHandler | None = text_handler

    def _emit(self, kind: str, message: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(kind, message)
            except Exception:
                pass

    def get_account(self) -> WeixinAccountState:
        return load_weixin_account(self.account_path)

    def get_status(self) -> dict[str, Any]:
        acct = self.get_account()
        polling = self._poll_task is not None and not self._poll_task.done()
        qr_dict = self._qr_state.to_dict()
        if acct.is_connected and qr_dict["status"] == "idle":
            qr_dict["status"] = "confirmed"
            qr_dict["message"] = "微信通道已绑定"
        return {
            "connected": acct.is_connected,
            "polling": polling,
            "bot_id_hint": _mask_id(acct.bot_id),
            "user_id_hint": _mask_id(acct.user_id),
            "has_context_token": bool(acct.context_token.strip()),
            "base_url": acct.base_url or self.base_url,
            "connected_at": acct.connected_at or None,
            "last_inbound_at": acct.last_inbound_at or None,
            "messages_received": self._messages_received,
            "poll_error": self._poll_error,
            "qr_login": qr_dict,
        }

    async def start_qr_login(
        self,
        *,
        force: bool = False,
        timeout_seconds: float = 300.0,
    ) -> dict[str, Any]:
        async with self._qr_lock:
            if (
                not force
                and self._qr_task is not None
                and not self._qr_task.done()
                and self._qr_state.qrcode_url
            ):
                return self.get_status()

            if self._qr_task is not None and not self._qr_task.done():
                self._qr_task.cancel()
                try:
                    await self._qr_task
                except BaseException:
                    pass

            existing = self.get_account()
            local_tokens = [existing.token] if existing.token.strip() else []
            qr_resp = await self.client.fetch_qr_code(
                bot_type=self.bot_type,
                local_tokens=local_tokens,
            )
            qrcode = str(qr_resp.get("qrcode") or "")
            qrcode_url = str(qr_resp.get("qrcode_img_content") or "")

            self._pending_verify_code = None
            self._verify_event.clear()
            self._qr_state = WeixinQrFlowState(
                status="waiting_scan",
                qrcode_url=qrcode_url,
                message="请打开手机微信扫描下方二维码确认绑定",
                started_at=datetime.now(timezone.utc).isoformat(),
            )

            async def _poll_qr() -> None:
                deadline = asyncio.get_running_loop().time() + max(timeout_seconds, 15.0)
                cur_base = self.base_url
                cur_qrcode = qrcode
                refreshes = 0
                try:
                    while asyncio.get_running_loop().time() < deadline:
                        verify_to_send = self._pending_verify_code
                        res = await self.client.poll_qr_status(
                            qrcode=cur_qrcode,
                            base_url=cur_base,
                            verify_code=verify_to_send,
                        )
                        st = str(res.get("status") or "wait")
                        if st == "wait":
                            await asyncio.sleep(1.0)
                            continue
                        if st == "scaned":
                            self._pending_verify_code = None
                            self._qr_state.status = "scanned"
                            self._qr_state.needs_verify_code = False
                            self._qr_state.message = "已扫码，请在手机微信上点击确认登录"
                            await asyncio.sleep(1.0)
                            continue
                        if st == "scaned_but_redirect":
                            host = str(res.get("redirect_host") or "").strip()
                            if host:
                                cur_base = f"https://{host}" if not host.startswith("http") else host
                            self._qr_state.status = "scanned"
                            self._qr_state.message = "已扫码，正在完成节点切换与确认..."
                            await asyncio.sleep(0.5)
                            continue
                        if st == "need_verifycode":
                            self._qr_state.status = "need_verifycode"
                            self._qr_state.needs_verify_code = True
                            self._qr_state.message = (
                                "验证码不匹配，请重新输入手机微信显示的数字配对码"
                                if verify_to_send
                                else "请输入手机微信上显示的数字配对码以完成连接"
                            )
                            self._pending_verify_code = None
                            self._verify_event.clear()
                            try:
                                await asyncio.wait_for(self._verify_event.wait(), timeout=120.0)
                            except asyncio.TimeoutError:
                                self._qr_state.status = "expired"
                                self._qr_state.error = "等待输入配对码超时"
                                return
                            continue
                        if st == "expired":
                            refreshes += 1
                            if refreshes > 3:
                                self._qr_state.status = "expired"
                                self._qr_state.error = "二维码多次过期，请重新发起扫码"
                                return
                            new_qr = await self.client.fetch_qr_code(
                                bot_type=self.bot_type,
                                local_tokens=local_tokens,
                            )
                            cur_qrcode = str(new_qr.get("qrcode") or "")
                            self._qr_state.qrcode_url = str(new_qr.get("qrcode_img_content") or "")
                            self._qr_state.status = "waiting_scan"
                            self._qr_state.message = "二维码已自动刷新，请重新扫描"
                            continue
                        if st == "binded_redirect":
                            self._qr_state.status = "confirmed"
                            self._qr_state.needs_verify_code = False
                            self._qr_state.completed_at = datetime.now(timezone.utc).isoformat()
                            self._qr_state.message = "微信已绑定过当前实例，原有凭证有效"
                            self._emit("system", "微信扫码确认：沿用现有绑定凭证")
                            return
                        if st == "confirmed":
                            bot_token = str(res.get("bot_token") or "").strip()
                            bot_id = str(res.get("ilink_bot_id") or "").strip()
                            user_id = str(res.get("ilink_user_id") or "").strip()
                            acct_base = str(res.get("baseurl") or cur_base).strip() or self.base_url
                            prev = self.get_account()
                            saved = WeixinAccountState(
                                token=bot_token,
                                bot_id=bot_id,
                                base_url=acct_base,
                                user_id=user_id,
                                context_token=prev.context_token if prev.user_id == user_id else "",
                                sync_buf=prev.sync_buf if prev.bot_id == bot_id else "",
                                connected_at=datetime.now(timezone.utc).isoformat(),
                                last_inbound_at=prev.last_inbound_at if prev.user_id == user_id else "",
                            )
                            save_weixin_account(self.account_path, saved)
                            self._qr_state.status = "confirmed"
                            self._qr_state.needs_verify_code = False
                            self._qr_state.completed_at = saved.connected_at
                            self._qr_state.message = "微信扫码绑定成功！建议在微信里给机器人发一句 /status 激活实时推送会话"
                            self._emit("system", f"微信通道绑定成功 (user={_mask_id(user_id)})")
                            if self._text_handler is not None or self._poll_task is None:
                                await self.start_polling(text_handler=self._text_handler)
                            return
                        if st == "verify_code_blocked":
                            self._qr_state.status = "failed"
                            self._qr_state.error = "配对码错误次数过多，请稍后重试"
                            return
                        await asyncio.sleep(1.0)
                    self._qr_state.status = "expired"
                    self._qr_state.error = "扫码超时，请重新获取二维码"
                except asyncio.CancelledError:
                    self._qr_state = WeixinQrFlowState(status="idle")
                    raise
                except Exception as exc:
                    self._qr_state.status = "failed"
                    self._qr_state.error = str(exc)

            self._qr_task = asyncio.create_task(_poll_qr(), name="cairn-weixin-qr-login")
        return self.get_status()

    def submit_verify_code(self, code: str) -> dict[str, Any]:
        clean = code.strip()
        if not clean:
            raise ValueError("配对码不能为空")
        self._pending_verify_code = clean
        self._qr_state.message = "已提交配对码，正在校验..."
        self._verify_event.set()
        return self.get_status()

    async def cancel_qr_login(self) -> dict[str, Any]:
        async with self._qr_lock:
            if self._qr_task is not None and not self._qr_task.done():
                self._qr_task.cancel()
                try:
                    await self._qr_task
                except BaseException:
                    pass
            self._qr_task = None
            self._qr_state = WeixinQrFlowState(status="idle")
        return self.get_status()

    async def logout(self) -> dict[str, Any]:
        await self.cancel_qr_login()
        await self.stop_polling()
        if self.account_path.exists():
            try:
                self.account_path.unlink()
            except OSError:
                pass
        self._qr_state = WeixinQrFlowState(status="idle")
        self._poll_error = None
        return self.get_status()

    async def start_polling(self, *, text_handler: WeixinTextHandler | None = None) -> dict[str, Any]:
        if text_handler is not None:
            self._text_handler = text_handler
        acct = self.get_account()
        if not acct.is_connected:
            return self.get_status()
        async with self._poll_lock:
            if self._poll_task is not None and not self._poll_task.done():
                return self.get_status()
            self._poll_stop.clear()
            self._poll_error = None

            async def _poll_loop() -> None:
                backoff = 2.0
                self._emit("system", "微信 iLink 后台长轮询已启动")
                try:
                    while not self._poll_stop.is_set():
                        cur = self.get_account()
                        if not cur.is_connected:
                            break
                        try:
                            resp = await self.client.get_updates(
                                base_url=cur.base_url or self.base_url,
                                token=cur.token,
                                sync_buf=cur.sync_buf,
                                timeout=35.0,
                            )
                            ret = resp.get("ret", 0)
                            errcode = resp.get("errcode", 0)
                            if errcode == SESSION_EXPIRED_ERRCODE or ret == SESSION_EXPIRED_ERRCODE:
                                self._poll_error = "微信会话已过期（errcode=-14），请重新扫码绑定"
                                self._emit("warning", self._poll_error)
                                await asyncio.sleep(30.0)
                                continue
                            if ret not in (0, None):
                                self._poll_error = f"getupdates ret={ret} errmsg={resp.get('errmsg', '')}"
                                await asyncio.sleep(min(backoff, 30.0))
                                backoff = min(backoff * 2.0, 30.0)
                                continue

                            self._poll_error = None
                            backoff = 2.0
                            new_buf = resp.get("get_updates_buf")
                            msgs = resp.get("msgs") or []
                            dirty = False
                            if isinstance(new_buf, str) and new_buf != cur.sync_buf:
                                cur.sync_buf = new_buf
                                dirty = True

                            for msg in msgs:
                                if not isinstance(msg, dict):
                                    continue
                                from_uid = str(msg.get("from_user_id") or "").strip()
                                ctx_tok = str(msg.get("context_token") or "").strip()
                                if from_uid and msg.get("message_type") in (None, MESSAGE_TYPE_USER):
                                    cur.user_id = from_uid
                                    if ctx_tok:
                                        cur.context_token = ctx_tok
                                    cur.last_inbound_at = datetime.now(timezone.utc).isoformat()
                                    dirty = True
                                    self._messages_received += 1
                                    text = extract_inbound_text(msg)
                                    if text:
                                        reply = await self._handle_inbound_text(from_uid, text)
                                        if reply:
                                            try:
                                                await self.client.send_text(
                                                    base_url=cur.base_url or self.base_url,
                                                    token=cur.token,
                                                    to_user_id=from_uid,
                                                    text=reply,
                                                    context_token=ctx_tok or cur.context_token or None,
                                                )
                                            except Exception as exc:
                                                self._poll_error = f"回复微信消息失败: {exc}"
                            if dirty:
                                save_weixin_account(self.account_path, cur)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self._poll_error = str(exc)
                            await asyncio.sleep(min(backoff, 30.0))
                            backoff = min(backoff * 2.0, 30.0)
                finally:
                    self._emit("system", "微信 iLink 后台长轮询已停止")

            self._poll_task = asyncio.create_task(_poll_loop(), name="cairn-weixin-poll")
        return self.get_status()

    async def _handle_inbound_text(self, from_uid: str, text: str) -> str | None:
        if self._text_handler is not None:
            try:
                reply = await self._text_handler(from_uid, text)
                if reply:
                    return reply
            except Exception as exc:
                return f"指令执行失败：{exc}"
        low = text.strip().lower()
        if low in ("hi", "hello", "ping", "测试", "绑定"):
            return "Cairn 微信通道已连通！后续宏观策略与实时信号将自动推送到这里，发送 /help 查看可用指令。"
        return None

    async def stop_polling(self) -> None:
        async with self._poll_lock:
            self._poll_stop.set()
            if self._poll_task is not None and not self._poll_task.done():
                self._poll_task.cancel()
                try:
                    await self._poll_task
                except BaseException:
                    pass
            self._poll_task = None
