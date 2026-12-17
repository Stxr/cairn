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
from cairn.notify.lark_bot import (
    FeishuTarget,
    LarkAppNotifier,
    LarkCommandRouter,
    infer_receive_id_type,
    merge_feishu_targets,
    parse_receive_ids,
)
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
    assert "chats" in res.output
    assert "targets" in res.output
    assert "set-target" in res.output
    assert "rm-target" in res.output
    assert "--duration" in res.output


def test_parse_receive_ids_and_merge_feishu_targets() -> None:
    assert parse_receive_ids("") == []
    assert parse_receive_ids("ou_a, oc_b，oc_c; ou_a\noc_b ") == ["ou_a", "oc_b", "oc_c"]
    assert parse_receive_ids(["ou_a", "oc_b, oc_c", "ou_a"]) == ["ou_a", "oc_b", "oc_c"]

    merged = merge_feishu_targets(
        "ou_owner",
        [
            {
                "receive_id": "oc_grp1",
                "name": "宏观黄金群",
                "receive_id_type": "chat_id",
                "enabled": True,
                "strategies": ["macro_all_weather_custom", "gold_macro_gld_d1"],
                "receive_all": False,
                "receive_ops_alerts": False,
            },
            {
                "receive_id": "oc_grp2",
                "name": "黄金专群",
                "receive_id_type": "auto",
                "enabled": True,
                "strategies": ["gold_macro_gld_d1"],
                "receive_all": False,
                "receive_ops_alerts": False,
            },
        ],
    )
    assert [t.receive_id for t in merged] == ["ou_owner", "oc_grp1", "oc_grp2"]
    assert merged[0].is_default is True and merged[0].receive_all is True and merged[0].receive_ops_alerts is True
    assert merged[1].is_default is False and merged[1].receive_all is False and merged[1].receive_ops_alerts is False
    assert merged[1].strategies == ("macro_all_weather_custom", "gold_macro_gld_d1")
    assert merged[2].strategies == ("gold_macro_gld_d1",)


async def test_lark_app_notifier_multi_group_strategy_routing_and_unique_uuids() -> None:
    from cairn.notify.channel import NotificationKind, NotificationMessage

    class _CapturingMessageService:
        def __init__(self, fail_ids: set[str] | None = None) -> None:
            self.fail_ids = set(fail_ids or set())
            self.sent: list[dict[str, str]] = []

        async def acreate(self, req: object) -> object:
            rid = str(getattr(getattr(req, "request_body", None), "receive_id", ""))
            rid_type = str(getattr(req, "receive_id_type", ""))
            uid = str(getattr(getattr(req, "request_body", None), "uuid", "") or "")
            self.sent.append({"receive_id": rid, "receive_id_type": rid_type, "uuid": uid})
            if rid in self.fail_ids:
                return SimpleNamespace(success=lambda: False, code=230002, msg="Bot not in chat")
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    targets = [
        FeishuTarget(
            receive_id="ou_owner",
            name="默认私聊",
            enabled=True,
            receive_all=True,
            receive_ops_alerts=True,
            is_default=True,
        ),
        FeishuTarget(
            receive_id="oc_group_macro",
            name="宏观黄金群",
            enabled=True,
            strategies=("macro_all_weather_custom", "gold_macro_gld_d1"),
            receive_all=False,
            receive_ops_alerts=False,
            is_default=False,
        ),
        FeishuTarget(
            receive_id="oc_group_gold",
            name="仅黄金群",
            enabled=True,
            strategies=("gold_macro_gld_d1",),
            receive_all=False,
            receive_ops_alerts=False,
            is_default=False,
        ),
    ]

    svc = _CapturingMessageService()
    notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc))),
        targets=targets,
        max_retries=0,
    )

    # 1. `macro_all_weather_custom` -> hits DM + oc_group_macro (NOT oc_group_gold), with distinct UUIDs & inferred types
    sig_cyb = _sample_signal("159915.SZ")
    msg_cyb = NotificationMessage.from_signal(
        sig_cyb,
        kind=NotificationKind.SIGNAL,
        metadata={"strategy_instance": "macro_all_weather_custom", "strategy_type": "macro_all_weather"},
    )
    assert await notifier.send_message(msg_cyb) is True
    assert [(x["receive_id"], x["receive_id_type"]) for x in svc.sent] == [
        ("ou_owner", "open_id"),
        ("oc_group_macro", "chat_id"),
    ]
    assert len({x["uuid"] for x in svc.sent}) == 2  # Distinct UUIDs prevent Feishu cross-group dedup!

    # 2. `gold_macro_gld_d1` -> hits DM + oc_group_macro + oc_group_gold
    svc.sent.clear()
    sig_gold = _sample_signal("GLD.US")
    msg_gold = NotificationMessage.from_signal(
        sig_gold,
        kind=NotificationKind.SIGNAL,
        metadata={"strategy_instance": "gold_macro_gld_d1", "strategy_type": "gold_macro_all_weather"},
    )
    assert await notifier.send_message(msg_gold) is True
    assert [x["receive_id"] for x in svc.sent] == ["ou_owner", "oc_group_macro", "oc_group_gold"]
    assert len({x["uuid"] for x in svc.sent}) == 3

    # 3. Unsubscribed short-term strategy -> hits DM ONLY
    svc.sent.clear()
    sig_st = _sample_signal("7709.HK")
    msg_st = NotificationMessage.from_signal(
        sig_st,
        kind=NotificationKind.SIGNAL,
        metadata={"strategy_instance": "st_hk2x_fast_trend_d1", "strategy_type": "fast_trend_guard"},
    )
    assert await notifier.send_message(msg_st) is True
    assert [x["receive_id"] for x in svc.sent] == ["ou_owner"]

    # 4. Generic TEST & Ops Alert -> hit DM ONLY (do not spam topic groups)
    svc.sent.clear()
    msg_test = NotificationMessage.from_signal(sig_cyb, kind=NotificationKind.TEST)
    assert await notifier.send_message(msg_test) is True
    assert [x["receive_id"] for x in svc.sent] == ["ou_owner"]

    svc.sent.clear()
    assert await notifier.send_card({"schema": "2.0"}, ops_alert=True) is True
    assert [x["receive_id"] for x in svc.sent] == ["ou_owner"]

    # 5. Targeted TEST -> hits ONLY the explicitly requested group
    svc.sent.clear()
    msg_target_test = NotificationMessage.from_signal(
        sig_cyb,
        kind=NotificationKind.TEST,
        metadata={"feishu_target_ids": ["oc_group_gold"]},
    )
    assert await notifier.send_message(msg_target_test) is True
    assert [(x["receive_id"], x["receive_id_type"]) for x in svc.sent] == [("oc_group_gold", "chat_id")]

    # 6. Partial failure: DM succeeds while group fails -> both attempted, last_results & last_error preserved
    fail_svc = _CapturingMessageService(fail_ids={"oc_group_macro"})
    fail_notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=fail_svc))),
        targets=targets,
        max_retries=0,
    )
    assert await fail_notifier.send_message(msg_cyb) is False
    assert fail_notifier.last_results == {"ou_owner": True, "oc_group_macro": False}
    assert "oc_group_macro" in fail_notifier.last_error
    assert "230002" in fail_notifier.last_error

    # 7. Zero matching targets in SignalDispatcher -> skipped cleanly without error
    group_only_notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=svc))),
        targets=[targets[2]],  # only gold_macro_gld_d1
        max_retries=0,
    )
    svc.sent.clear()
    dispatcher = SignalDispatcher(notifiers=[group_only_notifier], cooldown_seconds=0)
    outcomes = await dispatcher.dispatch_message(msg_st, force=True)
    assert outcomes == {}
    assert dispatcher.last_errors == {}
    assert svc.sent == []


async def test_lark_app_notifier_list_bot_chats_pagination() -> None:
    class _FakeChatService:
        def __init__(self) -> None:
            self.calls = 0

        async def alist(self, req: object) -> object:
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    success=lambda: True,
                    code=0,
                    msg="ok",
                    data=SimpleNamespace(
                        items=[SimpleNamespace(chat_id="oc_grp_a", name="群A", chat_status="normal")],
                        has_more=True,
                        page_token="tok2",
                    ),
                )
            return SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(
                    items=[SimpleNamespace(chat_id="oc_grp_b", name="群B", chat_status="normal")],
                    has_more=False,
                    page_token="",
                ),
            )

    chat_svc = _FakeChatService()
    notifier = LarkAppNotifier(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="ou_owner",
        client=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(chat=chat_svc))),
    )
    chats = await notifier.list_bot_chats()
    assert chats == [
        {"chat_id": "oc_grp_a", "name": "群A", "chat_status": "normal"},
        {"chat_id": "oc_grp_b", "name": "群B", "chat_status": "normal"},
    ]
    assert chat_svc.calls == 2


def test_feishu_targets_sqlite_and_web_api(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from cairn.core.config import CairnSettings
    from cairn.web.app import create_app

    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_FEISHU_APP_ID="cli_test_app",
        CAIRN_FEISHU_APP_SECRET="sec_should_never_leak",
        CAIRN_FEISHU_RECEIVE_ID="ou_default_me",
        CAIRN_FEISHU_WS_ENABLED=False,
    )
    uni_path = tmp_path / "universe.yaml"
    uni_path.write_text("markets:\n  CN:\n    symbols:\n      - symbol: 159915.SZ\n", encoding="utf-8")
    strat_path = tmp_path / "strategies.yaml"
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    app = create_app(settings=cfg, universe_path=uni_path, strategies_path=strat_path)
    client = TestClient(app)

    # Initial GET returns implicit default target from .env
    r0 = client.get("/api/channels/feishu/targets")
    assert r0.status_code == 200
    t0 = r0.json()["targets"]
    assert len(t0) == 1
    assert t0[0]["receive_id"] == "ou_default_me"
    assert t0[0]["is_default"] is True
    assert t0[0]["receive_all"] is True

    # Add two scoped group targets
    for cid, cname in [("oc_grp_1", "策略群一"), ("oc_grp_2", "策略群二")]:
        r_add = client.post(
            "/api/channels/feishu/targets",
            json={
                "receive_id": cid,
                "name": cname,
                "enabled": True,
                "strategies": ["macro_all_weather_custom", "gold_macro_gld_d1"],
                "receive_all": False,
                "receive_ops_alerts": False,
            },
        )
        assert r_add.status_code == 200
        assert "sec_should_never_leak" not in r_add.text

    r1 = client.get("/api/channels/feishu/targets")
    assert [t["receive_id"] for t in r1.json()["targets"]] == ["ou_default_me", "oc_grp_1", "oc_grp_2"]

    # Upserting a strategy with `feishu_targets=["oc_grp_1"]` syncs ONLY non-receive_all targets
    r_st = client.post(
        "/api/monitor/strategies",
        json={
            "name": "gold_macro_gld_d1",
            "type": "gold_macro_all_weather",
            "enabled": True,
            "period": "day",
            "symbols": ["GLD.US"],
            "params": {},
            "channels": ["feishu", "weixin"],
            "buy_only": False,
            "feishu_targets": ["oc_grp_1"],
        },
    )
    assert r_st.status_code == 200
    by_id = {t["receive_id"]: t for t in r_st.json()["feishu_targets"]}
    assert "gold_macro_gld_d1" in by_id["oc_grp_1"]["strategies"]
    assert "gold_macro_gld_d1" not in by_id["oc_grp_2"]["strategies"]
    assert "macro_all_weather_custom" in by_id["oc_grp_2"]["strategies"]
    assert by_id["ou_default_me"]["receive_all"] is True

    # Delete oc_grp_2
    r_del = client.delete("/api/channels/feishu/targets/oc_grp_2")
    assert r_del.status_code == 200
    assert [t["receive_id"] for t in r_del.json()["targets"]] == ["ou_default_me", "oc_grp_1"]


async def test_ops_alert_and_macro_signal_respect_feishu_group_routing(tmp_path: Path) -> None:
    from cairn.core.config import CairnSettings
    from cairn.data.ops_log import OpsLogDatabase
    from cairn.notify.channel import NotificationKind, NotificationMessage
    from cairn.service.auth_service import AuthService
    from cairn.service.ops_service import OpsService
    from cairn.service.runtime_manager import RuntimeManager

    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_FEISHU_APP_ID="cli_test",
        CAIRN_FEISHU_APP_SECRET="sec_test",
        CAIRN_FEISHU_RECEIVE_ID="ou_owner_dm",
        CAIRN_FEISHU_WS_ENABLED=False,
        CAIRN_NOTIFY_CONSOLE=False,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_WEIXIN_ENABLED=False,
    )
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    uni_path = tmp_path / "universe.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path = tmp_path / "strategies.yaml"
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    # Configure two groups that ONLY subscribe to macro_all_weather_custom & gold_macro_gld_d1
    db.upsert_feishu_target(
        receive_id="oc_group_a",
        name="群A",
        enabled=True,
        strategies=["macro_all_weather_custom", "gold_macro_gld_d1"],
        receive_all=False,
        receive_ops_alerts=False,
    )
    db.upsert_feishu_target(
        receive_id="oc_group_b",
        name="群B",
        enabled=True,
        strategies=["macro_all_weather_custom", "gold_macro_gld_d1"],
        receive_all=False,
        receive_ops_alerts=False,
    )

    sent_ids: list[str] = []

    class _RecMsgSvc:
        async def acreate(self, req: object) -> object:
            sent_ids.append(str(getattr(getattr(req, "request_body", None), "receive_id", "")))
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    fake_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_RecMsgSvc())))

    # 1. RuntimeManager dispatcher routes subscribed vs unsubscribed strategy signals
    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)
    rt_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
    )
    dispatcher = rt_mgr.build_dispatcher()
    lark_ch = next(n for n in dispatcher.notifiers if isinstance(n, LarkAppNotifier))
    lark_ch._client = fake_client

    # Subscribed strategy -> DM + Group A + Group B
    await dispatcher.dispatch_message(
        NotificationMessage.from_signal(
            _sample_signal("159915.SZ"),
            kind=NotificationKind.SIGNAL,
            metadata={"strategy_instance": "macro_all_weather_custom", "strategy_type": "macro_all_weather"},
        ),
        force=True,
    )
    assert sent_ids == ["ou_owner_dm", "oc_group_a", "oc_group_b"]

    # Unsubscribed strategy (e.g. etf_flow_regime or fast_trend_guard) -> DM ONLY
    sent_ids.clear()
    await dispatcher.dispatch_message(
        NotificationMessage.from_signal(
            _sample_signal("7709.HK"),
            kind=NotificationKind.SIGNAL,
            metadata={"strategy_instance": "st_hk2x_fast_trend_d1", "strategy_type": "fast_trend_guard"},
        ),
        force=True,
    )
    assert sent_ids == ["ou_owner_dm"]

    # 2. OpsService ops alert -> DM ONLY (never spams topic groups)
    sent_ids.clear()
    ops_svc = OpsService(
        settings=cfg,
        auth_service=auth_svc,
        state_db=db,
        store=store,
        ops_db=OpsLogDatabase(cfg.cairn_data_dir / "cairn_ops.sqlite"),
        platform_name="linux",
    )
    real_builder = ops_svc._build_lark_notifier

    def _patched_builder() -> LarkAppNotifier | None:
        n = real_builder()
        if n is not None:
            n._client = fake_client
        return n

    ops_svc._build_lark_notifier = _patched_builder  # type: ignore[method-assign]
    outcomes = await ops_svc.send_ops_alert(
        title="测试运维告警",
        job_name="daily-sync-apac",
        summary="不应推送至业务策略群",
    )
    assert outcomes["feishu_app"] is True
    assert sent_ids == ["ou_owner_dm"]
