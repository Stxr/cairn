"""Unit tests for native `lark-oapi` Card 2.0 builders, Self-Built App notifier, and WS router."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cairn.cli.main import app as cli_app
from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.notify.cards import (
    QuoteSnapshot,
    build_backtest_card,
    build_cache_card,
    build_catalog_search_card,
    build_catalog_sync_card,
    build_doctor_card,
    build_help_card,
    build_quote_card,
    build_signal_card,
    build_sync_card,
)
from cairn.notify.dispatcher import BaseNotifier, SignalDispatcher
from cairn.notify.lark_bot import LarkAppNotifier, LarkCommandRouter, infer_receive_id_type
from cairn.notify.slash_commands import (
    CAIRN_SLASH_COMMANDS,
    LarkSlashCommandManager,
    RemoteSlashCommand,
    SlashCommandApiError,
    SlashCommandSpec,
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
    assert len(fail_svc.requests) == 1  # non-transient permission error must NOT retry


async def test_lark_app_notifier_retries_transient_errors_and_recovers() -> None:
    class _FlakyService:
        def __init__(self, outcomes: list[object]) -> None:
            self._outcomes = list(outcomes)
            self.calls = 0

        async def acreate(self, req: object) -> object:
            self.calls += 1
            item = self._outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    # 1. Transient network error followed by success -> recovers on 2nd attempt
    svc1 = _FlakyService(
        [
            ConnectionResetError("Server disconnected without sending a response."),
            SimpleNamespace(success=lambda: True, code=0, msg="ok"),
        ]
    )
    notifier1 = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="ou_owner_1",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc1))),
        max_retries=2,
        retry_backoff=0.0,
    )
    assert await notifier1.send(_sample_signal()) is True
    assert svc1.calls == 2
    assert notifier1.last_error == ""

    # 2. Transient Feishu rate-limit code (99991400) -> retries and succeeds
    svc2 = _FlakyService(
        [
            SimpleNamespace(success=lambda: False, code=99991400, msg="rate limit"),
            SimpleNamespace(success=lambda: True, code=0, msg="ok"),
        ]
    )
    notifier2 = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="ou_owner_1",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc2))),
        max_retries=2,
        retry_backoff=0.0,
    )
    assert await notifier2.send(_sample_signal()) is True
    assert svc2.calls == 2

    # 3. Exhausted retries -> returns False and preserves exact exception message in last_error
    svc3 = _FlakyService(
        [
            TimeoutError("connect timed out"),
            TimeoutError("connect timed out"),
            TimeoutError("connect timed out"),
        ]
    )
    notifier3 = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="ou_owner_1",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc3))),
        max_retries=2,
        retry_backoff=0.0,
    )
    assert await notifier3.send(_sample_signal()) is False
    assert svc3.calls == 3
    assert "TimeoutError" in notifier3.last_error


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


def test_slash_command_registry_and_help_card_alignment() -> None:
    names = [spec.command for spec in CAIRN_SLASH_COMMANDS]
    assert len(names) == len(set(names)), "Slash command names must be unique"
    assert len(names) <= 100
    for expected in (
        "ping",
        "help",
        "status",
        "doctor",
        "quote",
        "cache",
        "quota",
        "sync",
        "backtest",
        "watchlist",
        "catalog",
        "ai",
        "notify-test",
        "pause",
        "resume",
    ):
        assert expected in names

    # Help card table rows are derived directly from CAIRN_SLASH_COMMANDS
    help_card = build_help_card()
    table = next(el for el in help_card["body"]["elements"] if el["tag"] == "table")
    assert len(table["rows"]) == len(CAIRN_SLASH_COMMANDS)
    rendered_cmds = {r["cmd"].replace("*", "").lstrip("/") for r in table["rows"]}
    assert rendered_cmds == set(names)


class _FakeRawResp:
    def __init__(self, payload: dict) -> None:
        self.content = json.dumps(payload, ensure_ascii=False).encode("utf-8")


class _FakeSlashClient:
    """In-memory stub of Feishu `/open-apis/application/v7/app_slash_commands`."""

    def __init__(self, initial: list[dict] | None = None, fail_code: int = 0) -> None:
        self._items: dict[str, dict] = {}
        for item in initial or []:
            self._items[item["command_id"]] = dict(item)
        self._seq = 100
        self.fail_code = fail_code
        self.calls: list[tuple[str, str, dict | None]] = []

    async def arequest(self, req: object) -> SimpleNamespace:
        method = str(getattr(req, "http_method").name)
        uri = str(getattr(req, "uri"))
        body = getattr(req, "body", None)
        self.calls.append((method, uri, body))

        if self.fail_code:
            payload = {"code": self.fail_code, "msg": "lacks permission", "data": {}}
            return SimpleNamespace(
                code=self.fail_code,
                msg="lacks permission",
                raw=_FakeRawResp(payload),
                success=lambda: False,
            )

        if method == "GET" and uri == "/open-apis/application/v7/app_slash_commands":
            payload = {"code": 0, "msg": "", "data": {"items": list(self._items.values())}}
        elif method == "POST" and uri == "/open-apis/application/v7/app_slash_commands":
            assert isinstance(body, dict)
            self._seq += 1
            cid = str(self._seq)
            item = {
                "command_id": cid,
                "command": body["command"],
                "description": body["description"],
                "icon": body.get("icon", {"icon_key": "skill_outlined"}),
            }
            self._items[cid] = item
            payload = {"code": 0, "msg": "", "data": {"command_id": cid, "app_slash_command": item}}
        elif method == "PATCH" and uri.startswith("/open-apis/application/v7/app_slash_commands/"):
            cid = uri.rsplit("/", 1)[-1]
            assert isinstance(body, dict) and cid in self._items
            self._items[cid]["description"] = body["description"]
            if "icon" in body:
                self._items[cid]["icon"] = body["icon"]
            payload = {"code": 0, "msg": "", "data": {"app_slash_command": self._items[cid]}}
        elif method == "DELETE" and uri.startswith("/open-apis/application/v7/app_slash_commands/"):
            cid = uri.rsplit("/", 1)[-1]
            self._items.pop(cid, None)
            payload = {"code": 0, "msg": "", "data": {}}
        else:
            raise AssertionError(f"Unexpected request: {method} {uri}")

        return SimpleNamespace(code=0, msg="", raw=_FakeRawResp(payload), success=lambda: True)


async def test_slash_command_manager_idempotent_sync_and_prune() -> None:
    specs = (
        SlashCommandSpec("ping", "连通检测", "Ping bot", "`/ping`"),
        SlashCommandSpec("doctor", "系统体检", "Run doctor", "`/doctor`"),
        SlashCommandSpec("sync", "同步行情", "Sync bars", "`/sync`"),
    )
    existing = [
        {
            "command_id": "1",
            "command": "ping",
            "description": {"default_value": "连通检测", "i18n": {"zh_cn": "连通检测", "en_us": "Ping bot"}},
            "icon": {"icon_key": "skill_outlined"},
        },
        {
            "command_id": "2",
            "command": "doctor",
            "description": {"default_value": "旧描述", "i18n": {"zh_cn": "旧描述", "en_us": "Old"}},
            "icon": {"icon_key": "skill_outlined"},
        },
        {
            "command_id": "3",
            "command": "legacy_cmd",
            "description": {"default_value": "旧命令", "i18n": {"zh_cn": "旧命令"}},
            "icon": {"icon_key": "skill_outlined"},
        },
    ]
    fake = _FakeSlashClient(initial=existing)
    mgr = LarkSlashCommandManager(client=fake)

    # Dry-run previews diff without mutating remote state
    dry = await mgr.sync_commands(specs, prune=True, dry_run=True)
    assert dry.dry_run is True
    assert dry.created == ["sync"]
    assert dry.updated == ["doctor"]
    assert dry.unchanged == ["ping"]
    assert dry.deleted == ["legacy_cmd"]
    assert len(fake.calls) == 1  # only GET

    # Live sync with prune=False creates missing & updates changed, keeps legacy_cmd
    rep1 = await mgr.sync_commands(specs, prune=False)
    assert rep1.ok is True
    assert rep1.created == ["sync"]
    assert rep1.updated == ["doctor"]
    assert rep1.unchanged == ["ping"]
    assert rep1.deleted == []

    # Re-running with prune=True leaves all 3 specs unchanged and removes legacy_cmd
    rep2 = await mgr.sync_commands(specs, prune=True)
    assert rep2.created == []
    assert rep2.updated == []
    assert set(rep2.unchanged) == {"ping", "doctor", "sync"}
    assert rep2.deleted == ["legacy_cmd"]
    assert rep2.remote_total == 3

    # Verify RemoteSlashCommand round-trip
    listed = await mgr.list_commands()
    assert len(listed) == 3
    assert all(isinstance(x, RemoteSlashCommand) for x in listed)

    # Missing scope error surfaces actionable hint
    denied_mgr = LarkSlashCommandManager(client=_FakeSlashClient(fail_code=99991672))
    with pytest.raises(SlashCommandApiError) as exc_info:
        await denied_mgr.list_commands()
    assert "application:app_slash_command:read" in str(exc_info.value)


async def test_cli_aligned_feishu_commands_router_and_cards(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    db.upsert_catalog_entries(
        [
            {"symbol": "700.HK", "market": "HK", "name_zh": "腾讯控股", "name_en": "Tencent", "asset_type": "STOCK"},
            {"symbol": "600519.SH", "market": "CN", "name_zh": "贵州茅台", "name_en": "Kweichow Moutai", "asset_type": "STOCK"},
        ]
    )
    store = MarketDataStore(tmp_path, db)

    async def _fake_doctor() -> dict:
        return {
            "member_id": "123456",
            "quote_level": "2",
            "auth_mode": "oauth",
            "execution_mode": "signal_only",
            "balances": [{"currency": "HKD", "net_assets": "50000", "total_cash": "50000", "buy_power": "50000"}],
            "packages": [{"key": "HK_LV1", "name": "港股 LV1", "description": "实时"}],
            "probe_quotes": [{"symbol": "700.HK", "last_done": "400.0", "volume": 100000, "timestamp": "2026-11-28 10:00:00"}],
            "quota": {"used": 2, "budget": 380},
            "disk_usage_mb": 1.25,
        }

    async def _fake_sync(*, symbols: list[str] | None = None, period: str = "1m", days: int = 15) -> dict:
        syms = symbols or ["700.HK"]
        return {
            "period": period,
            "days": days,
            "span_label": f"recent {days}d",
            "results": [
                {
                    "symbol": s,
                    "cache_hit_only": False,
                    "fetched_bars": 240,
                    "total_cached_bars": 1240,
                    "api_calls": 1,
                    "new_quota_consumed": False,
                    "note": "增量同步",
                }
                for s in syms
            ],
        }

    async def _fake_backtest(*, symbols: list[str], strategy: str = "ema_cross", period: str = "1m", days: int = 15) -> dict:
        return {
            "strategy": strategy,
            "period": period,
            "days": days,
            "results": [
                {
                    "symbol": s,
                    "market": "HK",
                    "bars_count": 500,
                    "total_return_pct": 3.45,
                    "buy_hold_return_pct": 1.20,
                    "sharpe_ratio": 1.85,
                    "max_drawdown_pct": 1.50,
                    "win_rate_pct": 66.7,
                    "closed_round_trips": 3,
                    "total_fees": 12.5,
                }
                for s in symbols
            ],
            "missing_symbols": [],
        }

    async def _fake_catalog_sync(*, markets: str = "CN,HK,US") -> dict:
        return {"total_catalog_size": 26000, "by_market": {"CN": 5000, "HK": 3000, "US": 18000}, "warnings": []}

    async def _fake_notify_test(sym: str) -> dict:
        return {"symbol": sym, "outcomes": {"console": True, "feishu_app": True}, "feishu_error": None}

    router = LarkCommandRouter(
        state_db=db,
        store=store,
        quota_budget=380,
        allowed_open_ids={"ou_admin"},
        doctor_runner=_fake_doctor,
        sync_runner=_fake_sync,
        backtest_runner=_fake_backtest,
        catalog_syncer=_fake_catalog_sync,
        notify_tester=_fake_notify_test,
        watchlist_provider=lambda market=None: {
            "total_count": 1,
            "by_market": {"HK": 1, "US": 0, "CN": 0},
            "items": [{"symbol": "700.HK", "name": "腾讯控股", "market": "HK", "session": "intraday", "cn_hard_locked": False}],
        },
        available_strategies=("ema_cross", "vwap_reversion"),
    )

    doc_card = await router.handle_text_command("/doctor", sender_open_id="ou_admin")
    assert doc_card is not None and doc_card["schema"] == "2.0" and "123456" in str(doc_card)
    assert build_doctor_card(await _fake_doctor())["config"]["width_mode"] == "fill"

    q_seed = await router.handle_text_command("/quota seed 700.HK,AAPL.US", sender_open_id="ou_admin")
    assert q_seed is not None and "已补登 2 个标的" in str(q_seed)

    sync_card = await router.handle_text_command("/sync 700.HK,AAPL.US 5m 30", sender_open_id="ou_admin")
    assert sync_card is not None and "5m" in sync_card["header"]["title"]["content"]
    assert "AAPL.US" in str(sync_card)
    assert build_sync_card(await _fake_sync())["schema"] == "2.0"

    bt_help = await router.handle_text_command("/backtest", sender_open_id="ou_admin")
    assert bt_help is not None and "vwap_reversion" in str(bt_help)

    bt_card = await router.handle_text_command("/backtest 700.HK vwap_reversion 5m 20", sender_open_id="ou_admin")
    assert bt_card is not None and "VWAP 量价通道回归" in bt_card["header"]["title"]["content"]
    assert "+3.45%" in str(bt_card)
    assert build_backtest_card(await _fake_backtest(symbols=["700.HK"]))["schema"] == "2.0"

    cat_search = await router.handle_text_command("/catalog 腾讯", sender_open_id="ou_admin")
    assert cat_search is not None and "700.HK" in str(cat_search)
    assert build_catalog_search_card("腾讯", [])["header"]["template"] == "orange"

    cat_sync = await router.handle_text_command("/catalog sync CN,HK", sender_open_id="ou_admin")
    assert cat_sync is not None and "26,000" in str(cat_sync)
    assert build_catalog_sync_card(await _fake_catalog_sync())["schema"] == "2.0"

    nt_card = await router.handle_text_command("/notify-test 700.HK", sender_open_id="ou_admin")
    assert nt_card is not None and "700.HK" in nt_card["header"]["title"]["content"]

    wl_list = await router.handle_text_command("/watchlist list HK", sender_open_id="ou_admin")
    assert wl_list is not None and "700.HK" in str(wl_list)


def test_cli_bot_subcommands_help() -> None:
    runner = CliRunner()
    res = runner.invoke(cli_app, ["bot", "--help"])
    assert res.exit_code == 0
    assert "sync-commands" in res.output
    assert "list-commands" in res.output
    assert "--duration" in res.output
