"""Offline unit tests for native Weixin iLink channel, free CN macro parsers, and D1 Macro All-Weather scanner."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.core.models import Bar, Market, Period, Signal, SignalSide, TradeSessionFilter
from cairn.data.cn_macro_free import (
    parse_csindex_csi300_pe,
    parse_eastmoney_cn10y,
    parse_eastmoney_cn_m,
    parse_eastmoney_cpi,
    parse_eastmoney_ppi,
)
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import MacroDataStore
from cairn.notify.dispatcher import BaseNotifier
from cairn.notify.weixin_bot import (
    WeixinAccountState,
    WeixinBotManager,
    WeixinNotifier,
    format_signal_weixin_text,
    load_weixin_account,
    save_weixin_account,
)
from cairn.service.auth_service import AuthService
from cairn.service.data_sync_service import DataSyncService
from cairn.service.macro_signal_service import MacroSignalService
from cairn.service.runtime_manager import RuntimeManager
from cairn.web.app import create_app


class _FakeWeixinIlinkClient:
    """Deterministic offline stub for WeixinIlinkClient."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.poll_step = 0
        self.verify_codes_seen: list[str] = []

    async def fetch_qr_code(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "qrcode": "qr_token_123",
            "qrcode_img_content": "https://liteapp.weixin.qq.com/q/test?qrcode=qr_token_123&bot_type=3",
        }

    async def poll_qr_status(
        self,
        *,
        qrcode: str,
        base_url: str | None = None,
        verify_code: str | None = None,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        self.poll_step += 1
        if self.poll_step == 1:
            return {"status": "scaned"}
        if not verify_code:
            return {"status": "need_verifycode"}
        self.verify_codes_seen.append(verify_code)
        return {
            "status": "confirmed",
            "bot_token": "wx_secret_token_never_leak",
            "ilink_bot_id": "bot_987654@im.bot",
            "ilink_user_id": "usr_123456@im.wechat",
            "baseurl": "https://ilinkai.weixin.qq.com",
        }

    async def get_updates(
        self,
        *,
        base_url: str,
        token: str,
        sync_buf: str = "",
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        if not sync_buf:
            return {
                "ret": 0,
                "get_updates_buf": "buf_v1",
                "msgs": [
                    {
                        "from_user_id": "usr_123456@im.wechat",
                        "message_type": 1,
                        "context_token": "ctx_tok_live_999",
                        "item_list": [{"type": 1, "text_item": {"text": "/ping"}}],
                    }
                ],
            }
        return {"ret": 0, "get_updates_buf": sync_buf, "msgs": []}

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
        self.sent.append(
            {
                "base_url": base_url,
                "token": token,
                "to_user_id": to_user_id,
                "text": text,
                "context_token": context_token,
            }
        )
        return {"ret": 0}


async def test_weixin_qr_login_verify_polling_and_notifier(tmp_path: Path) -> None:
    acct_path = tmp_path / "weixin_account.json"
    fake_cli = _FakeWeixinIlinkClient()

    async def _reply_handler(_uid: str, txt: str) -> str | None:
        return f"echo:{txt}" if txt.startswith("/") else None

    mgr = WeixinBotManager(acct_path, client=fake_cli, text_handler=_reply_handler)  # type: ignore[arg-type]

    st0 = await mgr.start_qr_login(force=True, timeout_seconds=10.0)
    assert st0["qr_login"]["qrcode_url"].startswith("https://liteapp.weixin.qq.com/")

    # Wait until verify code is requested, then submit
    for _ in range(40):
        cur = mgr.get_status()
        if cur["qr_login"]["needs_verify_code"]:
            mgr.submit_verify_code("4829")
            break
        await asyncio.sleep(0.05)

    # Wait for confirmation + automatic polling to ingest inbound message & context_token
    for _ in range(60):
        cur = mgr.get_status()
        if cur["connected"] and cur["has_context_token"]:
            break
        await asyncio.sleep(0.05)

    await mgr.stop_polling()

    status = mgr.get_status()
    assert status["connected"] is True
    assert status["has_context_token"] is True
    assert "wx_secret_token_never_leak" not in str(status)
    assert fake_cli.verify_codes_seen == ["4829"]

    saved = load_weixin_account(acct_path)
    assert saved.context_token == "ctx_tok_live_999"
    assert any(item["text"] == "echo:/ping" for item in fake_cli.sent)

    # Notifier sends D1 formatted signal using persisted credentials + context_token
    notifier = WeixinNotifier(acct_path, client=fake_cli)  # type: ignore[arg-type]
    sig = Signal(
        signal_id="sig:159915.SZ:1",
        strategy="macro_all_weather",
        symbol="159915.SZ",
        market=Market.CN,
        period=Period.DAY,
        side=SignalSide.BUY,
        price=2.557,
        timestamp=datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc),
        reason="宏观全天候 4/5亮灯：目标仓位 40% → 80%",
        indicators={"erp_pct": 5.8},
        target_weight=0.8,
    )
    ok = await notifier.send(sig)
    assert ok is True
    assert len(fake_cli.sent) >= 1
    last_sent = fake_cli.sent[-1]
    assert last_sent["to_user_id"] == "usr_123456@im.wechat"
    assert last_sent["context_token"] == "ctx_tok_live_999"
    assert "日线 (D1) 收盘触发" in last_sent["text"]
    md_preview = format_signal_weixin_text(sig, symbol_name="创业板ETF")
    assert "### 🟢 买入 / 加仓信号 · 159915.SZ" in md_preview
    assert "🟩🟩🟩🟩⬜ **`80%`**" in md_preview
    assert "股债性价比 ERP" in md_preview


def test_free_cn_macro_parsers() -> None:
    cn10y = parse_eastmoney_cn10y([{"SOLAR_DATE": "2026-11-30 00:00:00", "EMM00166466": 1.584}])
    assert cn10y == [{"trade_date": "20261130", "curve_term": "10.0000", "yield": "1.584000"}]

    pe = parse_csindex_csi300_pe([{"tradeDate": "20261130", "peg": 13.37}])
    assert pe == [{"ts_code": "000300.SH", "trade_date": "20261130", "pe": 13.37, "pe_ttm": 13.37}]

    cn_m = parse_eastmoney_cn_m(
        [{"REPORT_DATE": "2026-10-01 00:00:00", "CURRENCY": 1168959.97, "CURRENCY_SAME": 4.4, "BASIC_CURRENCY": 3590550.61, "BASIC_CURRENCY_SAME": 7.1}]
    )
    assert cn_m[0]["month"] == "202610" and cn_m[0]["m1_yoy"] == 4.4

    cpi = parse_eastmoney_cpi([{"REPORT_DATE": "2026-10-01 00:00:00", "NATIONAL_SAME": 0.7, "NATIONAL_BASE": 100.7}])
    assert cpi == [{"month": "202610", "nt_val": 100.7, "nt_yoy": 0.7}]

    ppi = parse_eastmoney_ppi([{"REPORT_DATE": "2026-10-01 00:00:00", "BASE_SAME": 5.7}])
    assert ppi == [{"month": "202610", "ppi_yoy": 5.7}]


async def test_macro_signal_service_triggers_once_and_fans_out_to_feishu_and_weixin(tmp_path: Path) -> None:
    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_LOGS_DIR=tmp_path / "logs",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        CAIRN_NOTIFY_CONSOLE=False,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_MACRO_WATCH_SYMBOLS="159915.SZ",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    macro = MacroDataStore(cfg.cairn_data_dir)
    uni_path = tmp_path / "universe.yaml"
    strat_path = tmp_path / "strategies.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    # Seed 65 daily bars for 159915.SZ where the final day crosses above SMA60 & ERP crosses >= 5.0
    base_dt = datetime(2026, 8, 1, 16, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    cn10y_rows: list[dict[str, Any]] = []
    idx_rows: list[dict[str, Any]] = []
    for i in range(65):
        dt = base_dt + timedelta(days=i)
        d8 = (dt + timedelta(hours=8)).strftime("%Y%m%d")
        close = 2.00 if i < 64 else 2.50  # breakout above SMA60 on final day
        bars.append(
            Bar(
                symbol="159915.SZ",
                market=Market.CN,
                period=Period.DAY,
                timestamp=dt,
                open=close,
                high=close * 1.01,
                low=close * 0.99,
                close=close,
                volume=100_000,
                raw_volume=1000,
                turnover=close * 100_000,
            )
        )
        cn10y_rows.append({"trade_date": d8, "curve_term": "10.0000", "yield": "2.000000"})
        # Before final day PE=20 (ERP=3.0% < 5%); on final day PE=12 (ERP=6.33% >= 5%)
        idx_rows.append({"ts_code": "000300.SH", "trade_date": d8, "pe": 20.0 if i < 64 else 12.0, "pe_ttm": 20.0 if i < 64 else 12.0})

    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
    macro.upsert_rows("macro", "CN10Y", cn10y_rows, unique_cols=["trade_date"], sort_col="trade_date")
    macro.upsert_rows("index_dailybasic", "000300.SH", idx_rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date")

    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)
    runtime_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
    )
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
    )

    # Inject recording Feishu + Weixin notifiers into build_dispatcher
    sent_log: list[tuple[str, str, str]] = []

    class _RecNotifier(BaseNotifier):
        def __init__(self, channel_name: str) -> None:
            self.name = channel_name

        async def send(self, signal: Signal) -> bool:
            sent_log.append((self.name, signal.symbol, signal.side.value))
            return True

    from cairn.notify.dispatcher import SignalDispatcher

    runtime_mgr.build_dispatcher = lambda: SignalDispatcher(  # type: ignore[method-assign]
        notifiers=[_RecNotifier("feishu"), _RecNotifier("weixin")],
        state_db=db,
        cooldown_seconds=0,
    )

    svc = MacroSignalService(
        runtime_manager=runtime_mgr,
        data_sync_service=sync_svc,
        state_db=db,
        store=store,
        macro_store=macro,
    )

    # 1st scan: triggers BUY signal on final bar and dispatches to BOTH feishu + weixin
    rep1 = await svc.run_scan(sync_data=False, refresh_macro=False, notify=True)
    assert rep1["sent_count"] == 1
    assert rep1["results"][0]["triggered_today"] is True
    assert rep1["results"][0]["notify_outcomes"] == {"feishu": True, "weixin": True}
    assert ("feishu", "159915.SZ", "BUY") in sent_log
    assert ("weixin", "159915.SZ", "BUY") in sent_log

    # 2nd scan on same day: deduplicated (0 duplicate notifications)
    rep2 = await svc.run_scan(sync_data=False, refresh_macro=False, notify=True)
    assert rep2["sent_count"] == 0
    assert rep2["results"][0]["skipped_reason"] == "already_dispatched_today"

    # Web API endpoints round-trip
    save_weixin_account(
        cfg.cairn_data_dir / "weixin_account.json",
        WeixinAccountState(token="secret_wx_tok", bot_id="b1@im.bot", user_id="u1@im.wechat"),
    )
    app = create_app(
        settings=cfg,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
        auth_service=auth_svc,
        data_sync_service=sync_svc,
        runtime_manager=runtime_mgr,
        dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)
    r_wx = client.get("/api/weixin/status")
    assert r_wx.status_code == 200
    assert "secret_wx_tok" not in r_wx.text
    assert r_wx.json()["connected"] is True

    r_ms = client.get("/api/ops/macro-signal")
    assert r_ms.status_code == 200
    assert r_ms.json()["watch_symbols"] == ["159915.SZ"]

    r_cfg = client.post("/api/ops/macro-signal/config", json={"symbols": ["159915.SZ", "399006.SZ"], "buy_only": True})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["watch_symbols"] == ["159915.SZ", "399006.SZ"]
    assert r_cfg.json()["buy_only"] is True

    # Unified Channels API: toggle channels dynamically in SQLite
    r_ch = client.get("/api/channels")
    assert r_ch.status_code == 200
    ch_keys = [c["key"] for c in r_ch.json()["channels"]]
    assert ch_keys == ["feishu", "weixin", "macos"]

    r_tog = client.post("/api/channels/weixin/toggle", json={"enabled": False})
    assert r_tog.status_code == 200
    wx_ch = next(c for c in r_tog.json()["channels"] if c["key"] == "weixin")
    assert wx_ch["enabled"] is False

    # Dynamic Monitor Strategies CRUD in SQLite (no longer hardcoded to YAML)
    r_create = client.post(
        "/api/monitor/strategies",
        json={
            "name": "cyb_custom_d1",
            "type": "macro_all_weather",
            "enabled": True,
            "period": "day",
            "symbols": ["159915.SZ"],
            "params": {"erp_threshold": 5.0},
            "channels": ["feishu", "weixin"],
            "buy_only": True,
        },
    )
    assert r_create.status_code == 200, r_create.text
    assert r_create.json()["strategy"]["channels"] == ["feishu", "weixin"]
    assert r_create.json()["strategy"]["buy_only"] is True

    r_list = client.get("/api/monitor/strategies")
    assert r_list.status_code == 200
    assert any(st["name"] == "cyb_custom_d1" for st in r_list.json()["strategies"])

    r_del = client.delete("/api/monitor/strategies/cyb_custom_d1")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


def test_notification_channel_render_separates_test_snapshot_and_signal() -> None:
    """Test and snapshot notifications must NEVER render as BUY/SELL trade alerts or log to signals_log."""
    from cairn.notify.cards import build_notification_card
    from cairn.notify.channel import NotificationKind, NotificationMessage
    from cairn.notify.weixin_bot import render_weixin_notification_markdown

    sig = Signal(
        signal_id="sig:159915.SZ:snap",
        strategy="macro_all_weather",
        symbol="159915.SZ",
        market=Market.CN,
        period=Period.DAY,
        side=SignalSide.BUY,
        price=2.557,
        timestamp=datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc),
        reason="今日仓位维持 80% 无变动",
        indicators={"ERP_PCT": 5.9},
        target_weight=0.8,
    )

    snap_msg = NotificationMessage.from_signal(sig, kind=NotificationKind.SNAPSHOT, symbol_name="创业板ETF")
    wx_snap = render_weixin_notification_markdown(snap_msg)
    feishu_snap = build_notification_card(snap_msg)
    assert "### 📋 盘后状态快照 · 159915.SZ" in wx_snap
    assert "买入 / 加仓信号" not in wx_snap
    assert feishu_snap["header"]["template"] == "blue"
    assert "快照" in feishu_snap["header"]["title"]["content"]

    test_msg = NotificationMessage.from_signal(sig, kind=NotificationKind.TEST, symbol_name="创业板ETF")
    wx_test = render_weixin_notification_markdown(test_msg)
    feishu_test = build_notification_card(test_msg)
    assert "### 🧪 通道联调测试 · 159915.SZ" in wx_test
    assert "买入 / 加仓信号" not in wx_test
    assert feishu_test["header"]["template"] == "indigo"


def test_weixin_notifier_retries_tokenless_on_stale_context_token(tmp_path: Path) -> None:
    from cairn.notify.weixin_bot import (
        WeixinAccountState,
        WeixinNotifier,
        load_weixin_account,
        save_weixin_account,
    )

    acct_path = tmp_path / "weixin_account.json"
    save_weixin_account(
        acct_path,
        WeixinAccountState(
            token="tok-1",
            bot_id="bot-1",
            user_id="user-1@im.wechat",
            context_token="stale-ctx-token",
        ),
    )

    calls: list[str | None] = []

    class _FallbackClient:
        async def send_text(self, *, context_token: str | None = None, **kwargs):
            calls.append(context_token)
            if context_token is not None:
                raise RuntimeError("sendmessage ret=-2 errcode=None errmsg=prepare failed")
            return {"message_id": 123456}

    notifier = WeixinNotifier(acct_path, client=_FallbackClient())  # type: ignore[arg-type]
    ok = asyncio.run(notifier.send_text_message("hello"))
    assert ok is True
    assert calls == ["stale-ctx-token", None]
    assert load_weixin_account(acct_path).context_token == ""


async def test_macro_signal_does_not_dedup_when_all_channels_fail_and_logs_ops_error(tmp_path: Path) -> None:
    """When every notification channel fails, dedup must NOT lock and errors must be logged to api_error_logs."""
    from cairn.core.config import CairnSettings
    from cairn.core.models import Bar, TradeSessionFilter
    from cairn.data.ops_log import OpsLogDatabase
    from cairn.data.storage import MarketDataStore
    from cairn.data.tushare import MacroDataStore
    from cairn.notify.channel import NotificationChannel
    from cairn.notify.dispatcher import SignalDispatcher
    from cairn.service.auth_service import AuthService
    from cairn.service.data_sync_service import DataSyncService
    from cairn.service.macro_signal_service import MacroSignalService
    from cairn.service.runtime_manager import RuntimeManager

    cfg = CairnSettings(
        CAIRN_HOME=tmp_path,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_MACRO_WATCH_SYMBOLS="159915.SZ",
    )
    cfg.ensure_dirs()
    db = StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(cfg.cairn_data_dir, db)
    macro = MacroDataStore(cfg.cairn_data_dir)
    uni_path = tmp_path / "universe.yaml"
    strat_path = tmp_path / "strategies.yaml"
    uni_path.write_text("markets: {}\n", encoding="utf-8")
    strat_path.write_text("strategies: []\n", encoding="utf-8")

    base_dt = datetime(2026, 8, 1, 16, 0, tzinfo=timezone.utc)
    bars: list[Bar] = []
    cn10y_rows: list[dict[str, Any]] = []
    idx_rows: list[dict[str, Any]] = []
    for i in range(65):
        dt = base_dt + timedelta(days=i)
        d8 = (dt + timedelta(hours=8)).strftime("%Y%m%d")
        close = 2.00 if i < 64 else 2.50
        bars.append(
            Bar(
                symbol="159915.SZ",
                market=Market.CN,
                period=Period.DAY,
                timestamp=dt,
                open=close,
                high=close * 1.01,
                low=close * 0.99,
                close=close,
                volume=100_000,
                raw_volume=1000,
                turnover=close * 100_000,
            )
        )
        cn10y_rows.append({"trade_date": d8, "curve_term": "10.0000", "yield": "2.000000"})
        idx_rows.append({"ts_code": "000300.SH", "trade_date": d8, "pe": 20.0 if i < 64 else 12.0, "pe_ttm": 20.0 if i < 64 else 12.0})

    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
    macro.upsert_rows("macro", "CN10Y", cn10y_rows, unique_cols=["trade_date"], sort_col="trade_date")
    macro.upsert_rows("index_dailybasic", "000300.SH", idx_rows, unique_cols=["ts_code", "trade_date"], sort_col="trade_date")

    auth_svc = AuthService(settings=cfg, state_db=db, store=store, env_path=cfg.env_file_path)
    runtime_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
        strategies_path=strat_path,
    )
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        universe_path=uni_path,
    )

    fail_mode = {"fail": True}

    class _ToggleChannel(NotificationChannel):
        def __init__(self, ch_name: str, err_text: str) -> None:
            self.name = ch_name
            self.channel_key = ch_name
            self.last_error = ""
            self._err_text = err_text

        async def deliver(self, rendered: Any) -> bool:
            if fail_mode["fail"]:
                self.last_error = self._err_text
                return False
            self.last_error = ""
            return True

    runtime_mgr.build_dispatcher = lambda: SignalDispatcher(  # type: ignore[method-assign]
        notifiers=[
            _ToggleChannel("feishu_app", "RemoteProtocolError: Server disconnected"),
            _ToggleChannel("weixin", "微信 iLink 会话已失效"),
        ],
        state_db=db,
        cooldown_seconds=0,
    )

    svc = MacroSignalService(
        runtime_manager=runtime_mgr,
        data_sync_service=sync_svc,
        state_db=db,
        store=store,
        macro_store=macro,
    )

    # 1st scan: all channels fail -> must NOT lock dedup, must capture notify_errors & api_error_logs
    rep1 = await svc.run_scan(sync_data=False, refresh_macro=False, notify=True)
    assert rep1["sent_count"] == 0
    r0 = rep1["results"][0]
    assert r0["notified"] is False
    assert r0["delivery_failed"] is True
    assert r0["notify_outcomes"] == {"feishu_app": False, "weixin": False}
    assert "Server disconnected" in r0["notify_errors"]["feishu_app"]
    assert "会话已失效" in r0["notify_errors"]["weixin"]

    ops_db = OpsLogDatabase(cfg.cairn_data_dir / "cairn_ops.sqlite")
    errs = ops_db.list_api_errors(source="notify", limit=10)
    assert len(errs) == 2
    assert {e["endpoint"] for e in errs} == {"feishu_app:macro_signal", "weixin:macro_signal"}

    # 2nd scan after network recovers -> retries automatically and succeeds
    fail_mode["fail"] = False
    rep2 = await svc.run_scan(sync_data=False, refresh_macro=False, notify=True)
    assert rep2["sent_count"] == 1
    assert rep2["results"][0]["notified"] is True
    assert rep2["results"][0]["notify_outcomes"] == {"feishu_app": True, "weixin": True}

    # 3rd scan -> now deduplicated cleanly
    rep3 = await svc.run_scan(sync_data=False, refresh_macro=False, notify=True)
    assert rep3["sent_count"] == 0
    assert rep3["results"][0]["skipped_reason"] == "already_dispatched_today"



