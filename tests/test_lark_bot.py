"""Unit tests for native `lark-oapi` Card 2.0 builders, Self-Built App notifier, and WS router."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.cards import (
    QuoteSnapshot,
    build_cache_card,
    build_help_card,
    build_quote_card,
    build_signal_card,
)
from cairn.notify.dispatcher import BaseNotifier, SignalDispatcher
from cairn.notify.lark_bot import LarkAppNotifier, LarkCommandRouter, infer_receive_id_type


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


def _sample_quote(symbol: str = "AAPL.US", last: float = 357.92, prev: float = 355.58) -> QuoteSnapshot:
    return QuoteSnapshot(
        symbol=symbol,
        market=Market.from_symbol(symbol),
        last_done=last,
        prev_close=prev,
        open=358.45,
        high=359.50,
        low=355.64,
        volume=12_891_778,
        turnover=4_612_951_129.41,
        timestamp_str="2026-11-28 01:30:47",
    )


def test_infer_receive_id_type() -> None:
    assert infer_receive_id_type("oc_abc123") == "chat_id"
    assert infer_receive_id_type("ou_xyz789") == "open_id"
    assert infer_receive_id_type("on_union1") == "union_id"
    assert infer_receive_id_type("custom_uid") == "user_id"
    assert infer_receive_id_type("ou_xyz", configured="chat_id") == "chat_id"


def test_card_2_0_schema_and_native_tables() -> None:
    sig_card = build_signal_card(_sample_signal())
    assert sig_card["schema"] == "2.0"
    assert sig_card["header"]["template"] == "green"
    # Buttons live in Card 2.0 column_set with `behaviors: [{type: callback}]`
    btn_row = sig_card["body"]["elements"][-1]
    assert btn_row["tag"] == "column_set"
    btn0 = btn_row["columns"][0]["elements"][0]
    btn1 = btn_row["columns"][1]["elements"][0]
    assert btn0["behaviors"][0]["value"]["action"] == "ack"
    assert btn1["behaviors"][0]["value"]["action"] == "mute_1h"

    # Quote card dynamic coloring: up=green, down=red
    q_up = build_quote_card(_sample_quote(last=360.0, prev=355.0))
    q_dn = build_quote_card(_sample_quote(last=350.0, prev=355.0))
    assert q_up["schema"] == "2.0" and q_up["header"]["template"] == "green"
    assert q_dn["schema"] == "2.0" and q_dn["header"]["template"] == "red"

    # Help & Cache cards place native `table` strictly at root `body.elements`
    help_card = build_help_card()
    assert help_card["config"]["width_mode"] == "fill"
    assert any(el["tag"] == "table" for el in help_card["body"]["elements"])

    cache_card = build_cache_card(
        [{"symbol": "700.HK", "period": "1m", "session": "intraday", "bar_count": 4000, "earliest_ts": "2026-11-11", "latest_ts": "2026-11-27"}],
        cache_mb=0.44,
    )
    assert cache_card["config"]["width_mode"] == "fill"
    assert any(el["tag"] == "table" for el in cache_card["body"]["elements"])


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


async def test_lark_command_router_cards_and_callbacks(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    db.seed_month_symbols(["600519.SH", "AAPL.US"])
    store = MarketDataStore(tmp_path, db)
    dummy = _DummyNotifier()
    dispatcher = SignalDispatcher([dummy], state_db=db, cooldown_seconds=0)

    async def _fake_quote(sym: str) -> QuoteSnapshot | None:
        return _sample_quote(sym)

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

    # /ping returns Card 2.0 with open_id & chat_id
    pong = await router.handle_text_command("@_user_1 /ping", sender_open_id="ou_new", chat_id="oc_grp")
    assert pong is not None and pong["schema"] == "2.0"
    assert "ou_new" in str(pong) and "oc_grp" in str(pong)

    # Non-whitelisted user gets red notice card
    denied = await router.handle_text_command("/status", sender_open_id="ou_stranger")
    assert denied is not None and denied["header"]["template"] == "red"

    # Authorized commands return Card 2.0
    st = await router.handle_text_command("@_user_1 /status", sender_open_id="ou_admin")
    assert st is not None and st["schema"] == "2.0" and "2/380" in str(st)

    qt = await router.handle_text_command("/quote AAPL.US", sender_open_id="ou_admin")
    assert qt is not None and qt["schema"] == "2.0" and "AAPL.US" in qt["header"]["title"]["content"]

    quota_card = await router.handle_text_command("/quota", sender_open_id="ou_admin")
    assert quota_card is not None and any(el["tag"] == "table" for el in quota_card["body"]["elements"])

    # Card callback toggle_pause toggles dispatcher and returns updated card
    t_type, t_msg, updated = await router.handle_card_action({"action": "toggle_pause"}, operator_open_id="ou_admin")
    assert t_type == "info" and "暂停" in t_msg and updated is not None
    assert dispatcher.paused is True
    assert await dispatcher.dispatch(_sample_signal()) == {"_skipped_paused": True}

    await router.handle_text_command("/resume", sender_open_id="ou_admin")
    assert dispatcher.paused is False

    # Card action mute_1h mutes that symbol in dispatcher
    toast_type, toast_msg, _ = await router.handle_card_action(
        {"action": "mute_1h", "symbol": "600519.SH"},
        operator_open_id="ou_admin",
    )
    assert toast_type == "info" and "600519.SH" in toast_msg
    assert await dispatcher.dispatch(_sample_signal("600519.SH")) == {"_skipped_muted": True}
    assert await dispatcher.dispatch(_sample_signal("AAPL.US")) == {"dummy": True}

    # Card action refresh_quote returns updated quote card
    rt, rm, rcard = await router.handle_card_action(
        {"action": "refresh_quote", "symbol": "AAPL.US"},
        operator_open_id="ou_admin",
    )
    assert rt == "success" and rcard is not None and rcard["schema"] == "2.0"
