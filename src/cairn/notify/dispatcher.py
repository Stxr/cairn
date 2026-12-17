"""Multi-channel notification dispatcher: Channel + Renderer abstraction over Console, macOS, Feishu, and Weixin."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import hashlib
import hmac
import logging
import platform
import subprocess
import time
from typing import Any

import httpx
from rich.console import Console
from rich.panel import Panel

from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.notify.channel import (
    SHANGHAI_TZ,
    NotificationChannel,
    NotificationKind,
    NotificationMessage,
    format_weight_bar,
    indicator_display,
    strategy_display_name,
)

logger = logging.getLogger(__name__)


def compute_feishu_sign(secret: str, timestamp: int) -> str:
    """Compute Feishu custom bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    hmac_code = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


class BaseNotifier(NotificationChannel):
    """Backward-compatible base class for `NotificationChannel` subclasses."""

    async def deliver(self, rendered: Any) -> bool:
        raise NotImplementedError


class ConsoleNotifier(NotificationChannel):
    name = "console"
    channel_key = "console"

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()

    def render(self, message: NotificationMessage) -> Panel:
        local_ts = message.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
        sig = message.signal

        if message.kind == NotificationKind.TEST:
            border, panel_title = "cyan", "Cairn 通道联调测试（非真实信号）"
        elif message.kind == NotificationKind.SNAPSHOT:
            border, panel_title = "blue", "Cairn 盘后状态快照（今日无新信号）"
        elif message.kind == NotificationKind.ALERT:
            border = "bold red" if message.severity == "error" else "yellow"
            panel_title = "Cairn 系统运维告警"
        else:
            is_buy = sig is not None and sig.side == SignalSide.BUY
            border = "bold green" if is_buy else "bold red"
            panel_title = "Cairn 交易信号"

        lines: list[str] = []
        if sig is not None:
            sym_str = f"{sig.symbol} {message.symbol_name}".strip()
            strat_cn = message.strategy_name.strip() or strategy_display_name(sig)
            header = f"[bold]{sym_str}[/bold] ({sig.market.value} · {sig.period.value})"
            if message.kind == NotificationKind.SIGNAL:
                side_style = "bold green" if sig.side == SignalSide.BUY else "bold red"
                header += f"  [{side_style}]{sig.side.value}[/{side_style}] @ [bold]{sig.price:.4f}[/bold]"
            else:
                header += f"  参考价 [bold]{sig.price:.4f}[/bold]"
            lines.append(header)
            if sig.target_weight is not None:
                w_pct = sig.target_weight * 100.0
                lines.append(f"目标仓位: {format_weight_bar(w_pct)} {w_pct:.0f}% | 策略: {strat_cn} | 时间: {local_ts}")
            else:
                lines.append(f"策略: {strat_cn} | 时间: {local_ts}")
        else:
            lines.append(f"[bold]{message.title}[/bold]  ({local_ts})")

        lines.append(f"说明: {message.summary}")
        for k, v in message.fields:
            lines.append(f"{k}: {v}")
        ind_items = [
            f"{indicator_display(k, v)[0]}={indicator_display(k, v)[1]}"
            for k, v in message.indicators.items()
            if k not in ("target_weight", "TARGET_WEIGHT_PCT")
        ]
        if ind_items:
            lines.append("指标: " + ", ".join(ind_items[:6]))

        return Panel("\n".join(lines), title=panel_title, border_style=border)

    async def deliver(self, rendered: Any) -> bool:
        self.console.print(rendered)
        return True


class MacOSNotifier(NotificationChannel):
    name = "macos"
    channel_key = "macos"

    def render(self, message: NotificationMessage) -> dict[str, str]:
        sig = message.signal
        sym_display = f"{sig.symbol} {message.symbol_name}".strip() if sig else message.title
        if message.kind == NotificationKind.TEST:
            title = f"[测试] Cairn · {sym_display}"
            subtitle = "联调测试消息（非真实交易信号）"
            sound = "Pop"
        elif message.kind == NotificationKind.SNAPSHOT:
            w_s = f"目标仓位 {sig.target_weight * 100:.0f}%" if sig and sig.target_weight is not None else "无新调仓"
            title = f"[快照] Cairn · {sym_display}"
            subtitle = f"盘后状态快照 · {w_s}（今日无新信号）"
            sound = "Pop"
        elif message.kind == NotificationKind.ALERT:
            title = f"[告警] {message.title}"
            subtitle = "Cairn 运维告警"
            sound = "Basso"
        else:
            side = sig.side.value if sig else "SIGNAL"
            title = f"Cairn {side} · {sym_display}"
            strat_cn = (message.strategy_name.strip() or strategy_display_name(sig)) if sig else ""
            subtitle = (
                f"{strat_cn} @ {sig.price:.4f} ({sig.market.value})"
                if sig
                else message.title
            )
            sound = "Glass"
        return {
            "title": title,
            "subtitle": subtitle,
            "body": message.summary.replace("\n", " ")[:180],
            "sound": sound,
        }

    async def deliver(self, rendered: Any) -> bool:
        if platform.system() != "Darwin":
            return False
        title_esc = str(rendered["title"]).replace('"', '\\"')
        sub_esc = str(rendered["subtitle"]).replace('"', '\\"')
        msg_esc = str(rendered["body"]).replace('"', '\\"')
        sound = str(rendered.get("sound") or "Glass")
        script = f'display notification "{msg_esc}" with title "{title_esc}" subtitle "{sub_esc}" sound name "{sound}"'
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["osascript", "-e", script],
                check=False,
                capture_output=True,
                timeout=5,
            )
            return True
        except Exception:
            return False


class FeishuWebhookNotifier(NotificationChannel):
    name = "feishu"
    channel_key = "feishu"

    def __init__(self, webhook_url: str, secret: str = "", timeout: float = 10.0) -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()
        self.timeout = timeout

    def build_payload(self, signal: Signal, now_ts: int | None = None) -> dict[str, object]:
        return self.render(NotificationMessage.from_signal(signal, kind=NotificationKind.SIGNAL), now_ts=now_ts)

    def render(self, message: NotificationMessage, *, now_ts: int | None = None) -> dict[str, object]:
        ts = now_ts if now_ts is not None else int(time.time())
        local_time = message.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
        sig = message.signal

        if message.kind == NotificationKind.TEST:
            template, header_title = "indigo", f"[Cairn 测试] {message.title}"
        elif message.kind == NotificationKind.SNAPSHOT:
            template, header_title = "blue", f"[Cairn 快照] {message.title}"
        elif message.kind == NotificationKind.ALERT:
            template = "red" if message.severity == "error" else "orange"
            header_title = f"[Cairn 告警] {message.title}"
        else:
            is_buy = sig is not None and sig.side == SignalSide.BUY
            template = "green" if is_buy else "red"
            side_label = "买入信号 BUY" if is_buy else "卖出信号 SELL"
            sym_display = f"{sig.symbol} {message.symbol_name}".strip() if sig else ""
            header_title = (
                f"[Cairn] {side_label} · {sym_display} ({sig.market.value})"
                if sig
                else f"[Cairn] {message.title}"
            )

        body_lines: list[str] = []
        if sig is not None:
            sym_md = f"`{sig.symbol}` {message.symbol_name}".strip()
            body_lines.append(f"**标的**: {sym_md} ({sig.market.value})")
            exec_note = "仅信号推送（A股锁定只读）" if sig.market == Market.CN else "信号提醒"
            timing = "日线(D1)收盘触发 → 建议下个交易日开盘操作" if sig.period == Period.DAY else f"周期 `{sig.period.value}`"
            body_lines.append(f"**参考价**: `{sig.price:.4f}`  |  **时机**: {timing}")
            if sig.target_weight is not None:
                w_pct = sig.target_weight * 100.0
                body_lines.append(f"**目标仓位**: {format_weight_bar(w_pct)} **`{w_pct:.0f}%`**")
            strat_cn = message.strategy_name.strip() or strategy_display_name(sig)
            body_lines.append(f"**策略**: `{strat_cn}`  |  **模式**: {exec_note}")
        body_lines.append(f"**时间**: `{local_time}`")
        body_lines.append(f"**说明**: {message.summary}")
        for k, v in message.fields:
            body_lines.append(f"**{k}**: {v}")

        ind_lines = [
            f"- **{indicator_display(k, v)[0]}**: `{indicator_display(k, v)[1]}`"
            for k, v in message.indicators.items()
            if k not in ("target_weight", "TARGET_WEIGHT_PCT")
        ]
        if ind_lines:
            body_lines.append("\n**指标快照**:\n" + "\n".join(ind_lines[:6]))

        payload: dict[str, object] = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "template": template,
                    "title": {"tag": "plain_text", "content": header_title},
                },
                "elements": [{"tag": "markdown", "content": "\n".join(body_lines)}],
            },
        }
        if self.secret:
            payload["timestamp"] = str(ts)
            payload["sign"] = compute_feishu_sign(self.secret, ts)
        return payload

    async def deliver(self, rendered: Any) -> bool:
        if not self.webhook_url:
            return False
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.webhook_url, json=rendered)
            if resp.status_code != 200:
                return False
            data = resp.json()
            return data.get("code", 0) == 0


class SignalDispatcher:
    """Fans out `NotificationMessage` / `Signal` to enabled channels with cooldown & audit log."""

    def __init__(
        self,
        notifiers: list[NotificationChannel],
        state_db: StateDatabase | None = None,
        cooldown_seconds: int = 300,
    ) -> None:
        self.notifiers = notifiers
        self.state_db = state_db
        self.cooldown_seconds = cooldown_seconds
        self.paused: bool = False
        self._last_sent: dict[tuple[str, str, str], float] = {}
        self._muted_until: dict[str, float] = {}
        self.last_errors: dict[str, str] = {}

    def mute_symbol(self, symbol: str, seconds: int = 3600) -> None:
        self._muted_until[symbol.upper()] = time.monotonic() + max(seconds, 0)

    def is_muted(self, symbol: str, now: float | None = None) -> bool:
        until = self._muted_until.get(symbol.upper())
        if until is None:
            return False
        t = now if now is not None else time.monotonic()
        return t < until

    def is_in_cooldown(self, signal: Signal, now: float | None = None) -> bool:
        if self.cooldown_seconds <= 0:
            return False
        key = (signal.strategy, signal.symbol.upper(), signal.side.value)
        last = self._last_sent.get(key)
        t = now if now is not None else time.monotonic()
        return last is not None and (t - last) < self.cooldown_seconds

    async def _send_to_channel(self, channel: NotificationChannel, message: NotificationMessage) -> bool:
        # Backward compatibility for test stubs subclassing BaseNotifier and overriding only `send(signal)`
        if type(channel).deliver is BaseNotifier.deliver and message.signal is not None:
            return await channel.send(message.signal)
        return await channel.send_message(message)

    def _enrich_message(self, message: NotificationMessage) -> NotificationMessage:
        """Resolve strategy Chinese display name & symbol name ONCE before fanning out to all channels."""
        sig = message.signal
        if sig is None:
            return message

        strat_cn = message.strategy_name.strip() or strategy_display_name(sig)
        if strat_cn == sig.strategy and self.state_db is not None:
            try:
                row = self.state_db.get_monitor_strategy(sig.strategy)
                if row and row.get("type"):
                    resolved = strategy_display_name(str(row["type"]))
                    if resolved:
                        strat_cn = resolved
            except Exception:
                pass

        sym_name = message.symbol_name.strip()
        if not sym_name and self.state_db is not None:
            sym = sig.symbol.upper().strip()
            try:
                if hasattr(self.state_db, "resolve_symbol_name"):
                    sym_name = str(self.state_db.resolve_symbol_name(sym) or "").strip()
                else:
                    names = self.state_db.lookup_catalog_names([sym])
                    sym_name = str(names.get(sym) or "").strip()
                    if not sym_name:
                        st = self.state_db.get_static(sym)
                        if st and (st.name_zh or st.name_en):
                            sym_name = (st.name_zh or st.name_en).strip()
            except Exception:
                pass

        new_title = message.title
        if sym_name and sym_name not in new_title and sig.symbol in new_title:
            new_title = new_title.replace(sig.symbol, f"{sig.symbol} {sym_name}", 1)

        if (
            strat_cn == message.strategy_name
            and sym_name == message.symbol_name
            and new_title == message.title
        ):
            return message
        return replace(message, title=new_title, strategy_name=strat_cn, symbol_name=sym_name)

    async def dispatch_message(
        self,
        message: NotificationMessage,
        *,
        force: bool = False,
    ) -> dict[str, bool]:
        now = time.monotonic()
        message = self._enrich_message(message)
        sig = message.signal
        self.last_errors = {}
        cooldown_key: tuple[str, str, str] | None = None

        if message.kind == NotificationKind.SIGNAL and sig is not None:
            if not force and self.paused:
                return {"_skipped_paused": True}
            if not force and self.is_muted(sig.symbol, now=now):
                return {"_skipped_muted": True}
            if not force and self.is_in_cooldown(sig, now=now):
                return {"_skipped_cooldown": True}

            cooldown_key = (sig.strategy, sig.symbol.upper(), sig.side.value)
            self._last_sent[cooldown_key] = now
            if self.state_db is not None:
                self.state_db.log_signal(sig)

        target_set = (
            {c.strip().lower() for c in message.target_channels if c.strip()}
            if message.target_channels is not None
            else None
        )
        selected = [
            ch
            for ch in self.notifiers
            if (
                target_set is None
                or ch.channel_key.lower() in target_set
                or ch.name.lower() in target_set
            )
            and ch.accepts_message(message)
        ]
        results: dict[str, bool] = {}
        if not selected:
            return results
        outcomes = await asyncio.gather(
            *(self._send_to_channel(ch, message) for ch in selected),
            return_exceptions=True,
        )
        for ch, outcome in zip(selected, outcomes, strict=True):
            if isinstance(outcome, Exception):
                results[ch.name] = False
                err_str = f"{type(outcome).__name__}: {outcome}"
                self.last_errors[ch.name] = err_str
                logger.warning(
                    "Notification channel '%s' raised %s (symbol=%s)",
                    ch.name,
                    err_str,
                    sig.symbol if sig else "-",
                )
            else:
                ok = bool(outcome)
                results[ch.name] = ok
                if not ok:
                    ch_err = str(getattr(ch, "last_error", "") or "").strip()
                    self.last_errors[ch.name] = ch_err or "deliver returned False"
                    logger.warning(
                        "Notification channel '%s' failed: %s (symbol=%s)",
                        ch.name,
                        self.last_errors[ch.name],
                        sig.symbol if sig else "-",
                    )
        if cooldown_key is not None and results and not any(results.values()):
            self._last_sent.pop(cooldown_key, None)
        return results

    async def dispatch(self, signal: Signal, force: bool = False) -> dict[str, bool]:
        return await self.dispatch_message(
            NotificationMessage.from_signal(signal, kind=NotificationKind.SIGNAL),
            force=force,
        )
