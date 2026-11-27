"""Unit tests for native `lark-oapi` Self-Built App notifier and WebSocket command/card router."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.dispatcher import BaseNotifier, SignalDispatcher
from cairn.notify.lark_bot import (
    LarkAppNotifier,
    LarkCommandRouter,
    build_signal_card,
    infer_receive_id_type,
)


class _DummyNotifier(BaseNotifier):
    name = "dummy"

    def __init__(self) -> None:
        self.sent: list[Signal] = []

    async def send(self, signal: Signal) -> bool:
        self.sent.append(signal)
        return True


class _FakeLarkResp:
    def __init__(self, ok: bool = True, code: int = 0, msg: str = "ok") -> None:
        self._ok = ok
        self.code = code
        self.msg = msg

    def success(self) -> bool:
        return self._ok


class _FakeMessageService:
    def __init__(self, ok: bool = True) -> None:
        self.requests: list[object] = []
        self._ok = ok

    async def acreate(self, req: object) -> _FakeLarkResp:
        self.requests.append(req)
        return _FakeLarkResp(ok=self._ok, code=0 if self._ok else 99991672, msg="ok" if self._ok else "no scope")


def _sample_signal(symbol: str = "600519.SH") -> Signal:
    return Signal(
        signal_id="sig-lark-1",
        strategy="ema_cross",
        symbol=symbol,
        market=Market.from_symbol(symbol),
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=1472.36,
        timestamp=datetime(2026, 11, 27, 6, 30, tzinfo=timezone.utc),
        reason="EMA(9)上穿EMA(21)",
        indicators={"ema_9": 1473.1, "ema_21": 1470.5},
    )


def test_infer_receive_id_type() -> None:
    assert infer_receive_id_type("oc_abc123") == "chat_id"
    assert infer_receive_id_type("ou_xyz789") == "open_id"
    assert infer_receive_id_type("on_union1") == "union_id"
    assert infer_receive_id_type("custom_uid") == "user_id"
    assert infer_receive_id_type("ou_xyz", configured="chat_id") == "chat_id"


def test_build_signal_card_contains_buttons() -> None:
    card = build_signal_card(_sample_signal())
    assert card["header"]["template"] == "green"
    actions = card["elements"][-1]["actions"]
    assert len(actions) == 2
    assert actions[0]["value"]["action"] == "ack"
    assert actions[1]["value"]["action"] == "mute_1h"
    assert actions[1]["value"]["symbol"] == "600519.SH"


async def test_lark_app_notifier_send_success_and_error() -> None:
    svc = _FakeMessageService(ok=True)
    fake_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc)))
    notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="ou_owner_1",
        client=fake_client,
    )
    ok = await notifier.send(_sample_signal())
    assert ok is True
    assert notifier.last_error == ""
    assert len(svc.requests) == 1

    fail_svc = _FakeMessageService(ok=False)
    fail_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=fail_svc)))
    fail_notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="oc_group_1",
        client=fail_client,
    )
    assert await fail_notifier.send(_sample_signal()) is False
    assert "99991672" in fail_notifier.last_error


async def test_lark_command_router_and_card_mute(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    db.seed_month_symbols(["600519.SH", "AAPL.US"])
    store = MarketDataStore(tmp_path, db)
    dummy = _DummyNotifier()
    dispatcher = SignalDispatcher([dummy], state_db=db, cooldown_seconds=0)

    async def _fake_quote(sym: str) -> str:
        return f"{sym} 最新价: 1472.36"

    router = LarkCommandRouter(
        state_db=db,
        store=store,
        quota_budget=380,
        execution_mode="signal_only",
        dispatcher=dispatcher,
        allowed_open_ids={"ou_admin"},
        quote_fetcher=_fake_quote,
        status_provider=lambda: {"subscribed_count": 5, "bars_received": 12},
    )

    # /ping always replies with sender's open_id & chat_id even before whitelist
    pong = await router.handle_text_command("@_user_1 /ping", sender_open_id="ou_new", chat_id="oc_grp")
    assert pong is not None and "ou_new" in pong and "oc_grp" in pong

    # Non-whitelisted user blocked on control commands
    denied = await router.handle_text_command("/status", sender_open_id="ou_stranger")
    assert denied is not None and "未授权" in denied

    # Authorized commands
    st = await router.handle_text_command("@_user_1 /status", sender_open_id="ou_admin")
    assert st is not None and "2/380" in st and "bars_received" not in st and "12" in st

    qt = await router.handle_text_command("/quote 600519.SH", sender_open_id="ou_admin")
    assert qt == "600519.SH 最新价: 1472.36"

    # /pause & /resume control dispatcher
    await router.handle_text_command("/pause", sender_open_id="ou_admin")
    assert dispatcher.paused is True
    assert await dispatcher.dispatch(_sample_signal()) == {"_skipped_paused": True}

    await router.handle_text_command("/resume", sender_open_id="ou_admin")
    assert dispatcher.paused is False

    # Card action mute_1h mutes that symbol in dispatcher
    toast_type, toast_msg = router.handle_card_action(
        {"action": "mute_1h", "symbol": "600519.SH"},
        operator_open_id="ou_admin",
    )
    assert toast_type == "info"
    assert "600519.SH" in toast_msg
    assert await dispatcher.dispatch(_sample_signal("600519.SH")) == {"_skipped_muted": True}
    # Other symbol is NOT muted
    assert await dispatcher.dispatch(_sample_signal("AAPL.US")) == {"dummy": True}
