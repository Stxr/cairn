"""Multi-channel signal notification dispatcher: Feishu webhook, macOS native, and Rich console."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import platform
import subprocess
import time
from abc import ABC, abstractmethod
from zoneinfo import ZoneInfo

import httpx
from rich.console import Console
from rich.panel import Panel

from cairn.core.models import Market, Signal, SignalSide
from cairn.data.quota import StateDatabase

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def compute_feishu_sign(secret: str, timestamp: int) -> str:
    """Compute Feishu custom bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    hmac_code = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


class BaseNotifier(ABC):
    name: str = "base"

    @abstractmethod
    async def send(self, signal: Signal) -> bool:
        """Send notification for a signal. Returns True on success."""


class ConsoleNotifier(BaseNotifier):
    name = "console"

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()

    async def send(self, signal: Signal) -> bool:
        style = "bold green" if signal.side == SignalSide.BUY else "bold red"
        local_ts = signal.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
        ind_str = ", ".join(f"{k}={v}" for k, v in signal.indicators.items()) or "-"
        body = (
            f"[bold]{signal.symbol}[/bold] ({signal.market.value} · {signal.period.value})  "
            f"[{style}]{signal.side.value}[/{style}] @ [bold]{signal.price:.4f}[/bold]\n"
            f"策略: {signal.strategy} | 时间: {local_ts}\n"
            f"原因: {signal.reason}\n"
            f"指标: {ind_str}"
        )
        self.console.print(Panel(body, title="Cairn 交易信号", border_style=style))
        return True


class MacOSNotifier(BaseNotifier):
    name = "macos"

    async def send(self, signal: Signal) -> bool:
        if platform.system() != "Darwin":
            return False
        title = f"Cairn {signal.side.value} · {signal.symbol}"
        subtitle = f"{signal.strategy} @ {signal.price:.4f} ({signal.market.value})"
        msg = signal.reason.replace('"', '\\"').replace("\n", " ")
        title_esc = title.replace('"', '\\"')
        sub_esc = subtitle.replace('"', '\\"')
        script = f'display notification "{msg}" with title "{title_esc}" subtitle "{sub_esc}" sound name "Glass"'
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


class FeishuWebhookNotifier(BaseNotifier):
    name = "feishu"

    def __init__(self, webhook_url: str, secret: str = "", timeout: float = 10.0) -> None:
        self.webhook_url = webhook_url.strip()
        self.secret = secret.strip()
        self.timeout = timeout

    def build_payload(self, signal: Signal, now_ts: int | None = None) -> dict[str, object]:
        ts = now_ts if now_ts is not None else int(time.time())
        local_time = signal.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
        template = "green" if signal.side == SignalSide.BUY else "red"
        side_label = "买入信号 BUY" if signal.side == SignalSide.BUY else "卖出信号 SELL"
        exec_note = "仅信号推送（A股锁定只读）" if signal.market == Market.CN else "信号提醒"
        ind_lines = "\n".join(f"- **{k}**: `{v}`" for k, v in signal.indicators.items()) or "- 无"

        payload: dict[str, object] = {
            "msg_type": "interactive",
            "card": {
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
                    }
                ],
            },
        }
        if self.secret:
            payload["timestamp"] = str(ts)
            payload["sign"] = compute_feishu_sign(self.secret, ts)
        return payload

    async def send(self, signal: Signal) -> bool:
        if not self.webhook_url:
            return False
        payload = self.build_payload(signal)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.webhook_url, json=payload)
            if resp.status_code != 200:
                return False
            data = resp.json()
            return data.get("code", 0) == 0


class SignalDispatcher:
    """Fans out strategy signals to all enabled notifiers with cooldown deduplication & audit log."""

    def __init__(
        self,
        notifiers: list[BaseNotifier],
        state_db: StateDatabase | None = None,
        cooldown_seconds: int = 300,
    ) -> None:
        self.notifiers = notifiers
        self.state_db = state_db
        self.cooldown_seconds = cooldown_seconds
        self.paused: bool = False
        self._last_sent: dict[tuple[str, str, str], float] = {}
        self._muted_until: dict[str, float] = {}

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

    async def dispatch(self, signal: Signal, force: bool = False) -> dict[str, bool]:
        now = time.monotonic()
        if not force and self.paused:
            return {"_skipped_paused": True}
        if not force and self.is_muted(signal.symbol, now=now):
            return {"_skipped_muted": True}
        if not force and self.is_in_cooldown(signal, now=now):
            return {"_skipped_cooldown": True}

        key = (signal.strategy, signal.symbol.upper(), signal.side.value)
        self._last_sent[key] = now
        if self.state_db is not None:
            self.state_db.log_signal(signal)

        results: dict[str, bool] = {}
        if not self.notifiers:
            return results
        outcomes = await asyncio.gather(
            *(n.send(signal) for n in self.notifiers),
            return_exceptions=True,
        )
        for notifier, outcome in zip(self.notifiers, outcomes, strict=True):
            results[notifier.name] = bool(outcome) if not isinstance(outcome, Exception) else False
        return results
