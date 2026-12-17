"""Unit tests for Feishu signing, SignalDispatcher cooldown, and HistorySyncer cache-first logic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from cairn.core.models import Market, Period, Signal, SignalSide, TradeSessionFilter
from cairn.data.quota import AsyncSlidingWindowLimiter, StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.notify.dispatcher import (
    BaseNotifier,
    FeishuWebhookNotifier,
    SignalDispatcher,
    compute_feishu_sign,
)


class MemoryNotifier(BaseNotifier):
    name = "memory"

    def __init__(self) -> None:
        self.sent: list[Signal] = []

    async def send(self, signal: Signal) -> bool:
        self.sent.append(signal)
        return True


def test_feishu_payload_and_sign() -> None:
    notifier = FeishuWebhookNotifier("https://open.feishu.cn/open-apis/bot/v2/hook/test", secret="my-secret")
    sig = Signal(
        signal_id="s1",
        strategy="ema_cross",
        symbol="600519.SH",
        market=Market.CN,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=1472.36,
        timestamp=datetime(2026, 11, 27, 6, 30, tzinfo=timezone.utc),
        reason="金叉",
        indicators={"ema_9": 1473.0},
    )
    payload = notifier.build_payload(sig, now_ts=1700000000)
    assert payload["msg_type"] == "interactive"
    assert payload["timestamp"] == "1700000000"
    assert payload["sign"] == compute_feishu_sign("my-secret", 1700000000)


async def test_dispatcher_cooldown_and_audit_log(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    mem = MemoryNotifier()
    disp = SignalDispatcher([mem], state_db=db, cooldown_seconds=300)

    sig1 = Signal(
        signal_id="s-1",
        strategy="ema",
        symbol="700.HK",
        market=Market.HK,
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=352.0,
        timestamp=datetime.now(timezone.utc),
        reason="first",
    )
    sig2 = sig1.model_copy(update={"signal_id": "s-2", "reason": "duplicate within cooldown"})

    r1 = await disp.dispatch(sig1)
    r2 = await disp.dispatch(sig2)
    assert r1 == {"memory": True}
    assert r2 == {"_skipped_cooldown": True}
    assert len(mem.sent) == 1


@dataclass
class _FakeCandle:
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    turnover: Decimal
    trade_session: str = "Intraday"


class _FakeQuoteCtx:
    def __init__(self, candles: list[_FakeCandle]) -> None:
        self.candles = candles
        self.calls = 0

    async def history_candlesticks_by_offset(
        self, symbol, period, adjust_type, forward, count, time, trade_sessions
    ):
        self.calls += 1
        if time is None:
            return self.candles[-count:]
        tz = MARKET_TIMEZONES[Market.from_symbol(symbol)]
        cutoff = time.replace(tzinfo=tz).astimezone(timezone.utc)
        older = [c for c in self.candles if c.timestamp <= cutoff]
        return older[-count:]


async def test_history_syncer_cache_hit_skips_api(tmp_path: Path) -> None:
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    now = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
    fake_candles = [
        _FakeCandle(
            timestamp=now - timedelta(minutes=i),
            open=Decimal("100.0"),
            high=Decimal("101.0"),
            low=Decimal("99.0"),
            close=Decimal("100.5"),
            volume=50,
            turnover=Decimal("502500.0"),
        )
        for i in range(9, -1, -1)
    ]
    fake_ctx = _FakeQuoteCtx(fake_candles)
    syncer = HistorySyncer(
        quote_ctx=fake_ctx,  # type: ignore[arg-type]
        store=store,
        state_db=db,
        quota_budget=380,
        limiter=AsyncSlidingWindowLimiter(100, 1.0),
    )

    # 1st sync: pulls from fake API & caches locally
    rep1 = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=now - timedelta(minutes=10),
        end_dt=now,
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep1.cache_hit_only is False
    assert rep1.fetched_bars == 10
    assert rep1.api_calls == 1
    assert rep1.new_quota_consumed is True

    # 2nd sync on exact same historical range: 100% cache hit, 0 API calls!
    rep2 = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=now - timedelta(minutes=10),
        end_dt=now,
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep2.cache_hit_only is True
    assert rep2.api_calls == 0
    assert rep2.total_cached_bars == 10
    assert fake_ctx.calls == 1


async def test_history_syncer_reprobes_floor_after_tier_upgrade(tmp_path: Path) -> None:
    """When account upgrades 3yr -> 8yr (>12h after previous floor check), syncer extends head without re-fetching tail."""
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    now = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
    recent_start = now - timedelta(days=365 * 3)
    older_start = now - timedelta(days=365 * 8)

    recent_candles = [
        _FakeCandle(
            timestamp=recent_start + timedelta(minutes=i),
            open=Decimal("100.0"),
            high=Decimal("101.0"),
            low=Decimal("99.0"),
            close=Decimal("100.5"),
            volume=50,
            turnover=Decimal("502500.0"),
        )
        for i in range(5)
    ]
    older_candles = [
        _FakeCandle(
            timestamp=older_start + timedelta(minutes=i),
            open=Decimal("80.0"),
            high=Decimal("81.0"),
            low=Decimal("79.0"),
            close=Decimal("80.5"),
            volume=40,
            turnover=Decimal("322000.0"),
        )
        for i in range(5)
    ]
    # Seed 3yr cache with recorded floor date
    fake_ctx = _FakeQuoteCtx(older_candles + recent_candles)
    syncer = HistorySyncer(
        quote_ctx=fake_ctx,  # type: ignore[arg-type]
        store=store,
        state_db=db,
        quota_budget=380,
        limiter=AsyncSlidingWindowLimiter(100, 1.0),
    )
    # Use sync_symbol for recent range, then stamp a 3yr floor date
    await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=recent_start,
        end_dt=recent_start + timedelta(minutes=5),
        session=TradeSessionFilter.INTRADAY,
    )
    db.upsert_sync_coverage(
        symbol="600519.SH",
        period="1m",
        session="intraday",
        earliest_ts=recent_start,
        latest_ts=recent_start + timedelta(minutes=4),
        bar_count=5,
        history_floor_date=recent_start.strftime("%Y-%m-%d"),
    )
    calls_before = fake_ctx.calls

    # Within 12h of floor confirmation: requesting 8yr stays cache-hit (0 API calls)
    rep_recent = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=older_start,
        end_dt=recent_start + timedelta(minutes=4),
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep_recent.cache_hit_only is True
    assert rep_recent.api_calls == 0

    # Simulate >12h later (e.g. next trading day after upgrading to 80k HKD tier)
    stale_updated = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with db._connect() as conn:  # noqa: SLF001
        conn.execute(
            "UPDATE sync_coverage SET updated_at = ? WHERE symbol = '600519.SH'",
            (stale_updated,),
        )

    rep_upgraded = await syncer.sync_symbol(
        "600519.SH",
        Period.MIN_1,
        start_dt=older_start,
        end_dt=recent_start + timedelta(minutes=4),
        session=TradeSessionFilter.INTRADAY,
    )
    assert rep_upgraded.cache_hit_only is False
    assert rep_upgraded.fetched_bars == 5
    assert rep_upgraded.total_cached_bars == 10
    assert fake_ctx.calls == calls_before + 1


async def test_longbridge_derive_corp_actions_cn_hk_us_and_syncer_fallback(tmp_path: Path) -> None:
    """Longbridge ForwardAdjust vs NoAdjust affine derivation handles CN additive, HK mixed, and US mult."""
    from longbridge.openapi import AdjustType

    from cairn.core.models import AdjustMode, Bar, CorpAction, Market
    from cairn.data.syncer import derive_corp_actions_from_raw_and_fwd

    def _bar(sym: str, dt_utc: datetime, o: float, h: float, l: float, c: float, v: int = 1000) -> Bar:
        return Bar(
            symbol=sym,
            market=Market.from_symbol(sym),
            period=Period.DAY,
            timestamp=dt_utc,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=v,
            raw_volume=v,
            turnover=c * v,
        )

    # 1) CN ETF 1-for-3 split (159558.SZ on 2026-07-09)
    d1 = datetime(2026, 7, 6, 16, 0, tzinfo=timezone.utc)  # 2026-07-07 CN
    d2 = datetime(2026, 7, 7, 16, 0, tzinfo=timezone.utc)  # 2026-07-08 CN
    d3 = datetime(2026, 7, 8, 16, 0, tzinfo=timezone.utc)  # 2026-07-09 CN (ex-split)
    raw_etf = [
        _bar("159558.SZ", d1, 3.99, 4.23, 3.96, 4.14),
        _bar("159558.SZ", d2, 4.14, 4.35, 3.99, 4.215),
        _bar("159558.SZ", d3, 1.44, 1.546, 1.415, 1.546),
    ]
    fwd_etf = [
        _bar("159558.SZ", d1, 1.33, 1.41, 1.32, 1.38),
        _bar("159558.SZ", d2, 1.38, 1.45, 1.33, 1.405),
        _bar("159558.SZ", d3, 1.44, 1.546, 1.415, 1.546),
    ]
    etf_acts = derive_corp_actions_from_raw_and_fwd("159558.SZ", raw_etf, fwd_etf)
    assert len(etf_acts) == 1
    assert etf_acts[0].ex_date == "2026-07-09"
    assert etf_acts[0].split_ratio == 3.0
    assert etf_acts[0].cash_dividend == 0.0
    assert etf_acts[0].source == "longbridge_fwd_diff"

    # 2) CN stock additive cash dividend (000333.SZ: -3.48 RMB on 2025-06-12)
    c1 = datetime(2025, 6, 10, 16, 0, tzinfo=timezone.utc)  # 2025-06-11 CN
    c2 = datetime(2025, 6, 11, 16, 0, tzinfo=timezone.utc)  # 2025-06-12 CN
    raw_cn = [
        _bar("000333.SZ", c1, 74.0, 76.0, 73.5, 75.49),
        _bar("000333.SZ", c2, 71.5, 73.0, 71.0, 72.20),
    ]
    fwd_cn = [
        _bar("000333.SZ", c1, 70.52, 72.52, 70.02, 72.01),
        _bar("000333.SZ", c2, 71.5, 73.0, 71.0, 72.20),
    ]
    cn_acts = derive_corp_actions_from_raw_and_fwd("000333.SZ", raw_cn, fwd_cn)
    assert len(cn_acts) == 1
    assert cn_acts[0].ex_date == "2025-06-12"
    assert cn_acts[0].split_ratio == 1.0
    assert abs(cn_acts[0].cash_dividend - 3.48) < 0.02

    # 3) End-to-end HistorySyncer.sync_corp_actions respects quota guard & authoritative Tushare rows
    db = StateDatabase(tmp_path / "state.sqlite")
    store = MarketDataStore(tmp_path, db)
    store.save_bars(raw_etf, session=TradeSessionFilter.INTRADAY)

    class _AdjAwareQuoteCtx:
        def __init__(self) -> None:
            self.fwd_calls = 0

        async def history_candlesticks_by_offset(
            self, symbol, period, adjust_type, forward, count, time, sessions
        ):
            if adjust_type == AdjustType.ForwardAdjust:
                self.fwd_calls += 1
                return [
                    _FakeCandle(
                        timestamp=b.timestamp.astimezone().replace(tzinfo=None),
                        open=Decimal(str(b.open)),
                        high=Decimal(str(b.high)),
                        low=Decimal(str(b.low)),
                        close=Decimal(str(b.close)),
                        volume=b.volume,
                        turnover=Decimal(str(b.turnover)),
                    )
                    for b in fwd_etf
                ]
            return []

    ctx = _AdjAwareQuoteCtx()
    syncer = HistorySyncer(
        quote_ctx=ctx,  # type: ignore[arg-type]
        store=store,
        state_db=db,
        quota_budget=380,
        limiter=AsyncSlidingWindowLimiter(100, 1.0),
    )

    # Not yet in monthly quota -> strictly 0 API calls
    assert await syncer.sync_corp_actions("159558.SZ") == 0
    assert ctx.fwd_calls == 0

    # Once symbol is recorded in monthly quota -> derives split cleanly & fixes forward-adjusted bars
    db.seed_month_symbols(["159558.SZ"])
    saved = await syncer.sync_corp_actions("159558.SZ")
    assert saved == 1
    assert ctx.fwd_calls == 1
    fwd_loaded = store.load_bars("159558.SZ", Period.DAY, adjust=AdjustMode.FORWARD)
    assert [round(b.close, 3) for b in fwd_loaded] == [1.38, 1.405, 1.546]

    # Authoritative Tushare row on same date must not be overwritten by longbridge_fwd_diff
    db.upsert_corp_actions(
        [CorpAction(symbol="159558.SZ", ex_date="2026-07-09", cash_dividend=0.0, split_ratio=3.0, source="tushare_fund_adj")]
    )
    assert await syncer.sync_corp_actions("159558.SZ") == 0
    final_acts = db.get_corp_actions("159558.SZ")
    assert len(final_acts) == 1
    assert final_acts[0].source == "tushare_fund_adj"


def test_strategy_display_name_single_source_of_truth_all_registered() -> None:
    """Every registered strategy resolves directly to its class DISPLAY_NAME without any hardcoded duplicate map."""
    from cairn.notify.channel import strategy_display_name
    from cairn.strategy import STRATEGY_REGISTRY

    for key, cls in STRATEGY_REGISTRY.items():
        assert cls.DISPLAY_NAME, f"{key} must define DISPLAY_NAME"
        assert strategy_display_name(key) == cls.DISPLAY_NAME
    assert strategy_display_name("cairn_self_test") == "通道联调测试"


def test_all_channels_render_chinese_strategy_name_for_custom_instance() -> None:
    """Custom monitor instance IDs (e.g. `st_sndk_open_mom_1m`) must render Chinese DISPLAY_NAME on every channel."""
    import json
    from io import StringIO

    from rich.console import Console

    from cairn.core.models import Bar
    from cairn.notify.cards import build_notification_card
    from cairn.notify.channel import NotificationKind, NotificationMessage
    from cairn.notify.dispatcher import ConsoleNotifier, FeishuWebhookNotifier, MacOSNotifier
    from cairn.notify.weixin_bot import render_weixin_notification_markdown
    from cairn.strategy import create_strategy

    strat = create_strategy("open_momentum_intraday", name="st_sndk_open_mom_1m")
    bar = Bar(
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        timestamp=datetime(2026, 12, 2, 15, 17, tzinfo=timezone.utc),
        open=88.5,
        high=88.6,
        low=87.8,
        close=87.92,
        volume=12000,
        raw_volume=12000,
        turnover=1055040.0,
    )
    sig = strat.make_signal(
        bar,
        SignalSide.SELL,
        reason="盘中硬止损离场：较入场参考价回撤 -3.64%",
        indicators={"open_window_ret_pct": -1.21, "day_open": 89.0},
    )
    assert sig.strategy == "st_sndk_open_mom_1m"
    assert sig.strategy_display_name == "日内开盘动量（零隔夜）"

    msg = NotificationMessage.from_signal(sig, kind=NotificationKind.SIGNAL)
    assert msg.strategy_name == "日内开盘动量（零隔夜）"

    # 1. Feishu App Card 2.0 (header subtitle + visible fields show Chinese; hidden callback signal_id retains machine ID)
    card = build_notification_card(msg)
    assert "日内开盘动量（零隔夜）" in card["header"]["subtitle"]["content"]
    assert "st_sndk_open_mom_1m" not in card["header"]["subtitle"]["content"]
    fields_div = next(el for el in card["body"]["elements"] if el.get("tag") == "div")
    visible_fields = json.dumps(fields_div, ensure_ascii=False)
    assert "日内开盘动量（零隔夜）" in visible_fields
    assert "st_sndk_open_mom_1m" not in visible_fields
    assert "开盘窗口涨幅" in visible_fields
    assert "今日开盘价" in visible_fields

    # 2. Feishu Webhook
    hook_payload = FeishuWebhookNotifier("https://example.com/hook").render(msg, now_ts=1700000000)
    hook_text = json.dumps(hook_payload, ensure_ascii=False)
    assert "日内开盘动量（零隔夜）" in hook_text
    assert "st_sndk_open_mom_1m" not in hook_text

    # 3. Weixin Markdown
    wx_md = render_weixin_notification_markdown(msg)
    assert "| 策略 | 日内开盘动量（零隔夜） |" in wx_md
    assert "st_sndk_open_mom_1m" not in wx_md
    assert "开盘窗口涨幅" in wx_md

    # 4. macOS desktop notification
    mac_payload = MacOSNotifier().render(msg)
    assert "日内开盘动量（零隔夜）" in mac_payload["subtitle"]
    assert "st_sndk_open_mom_1m" not in mac_payload["subtitle"]

    # 5. Rich Console
    buf = StringIO()
    console_notifier = ConsoleNotifier(Console(file=buf, force_terminal=False, width=120))
    panel = console_notifier.render(msg)
    console_notifier.console.print(panel)
    out = buf.getvalue()
    assert "日内开盘动量（零隔夜）" in out
    assert "st_sndk_open_mom_1m" not in out


async def test_dispatcher_enriches_strategy_name_from_state_db_fallback(tmp_path: Path) -> None:
    """Even a raw Signal missing `strategy_display_name` resolves its Chinese name via StateDatabase monitor_strategies."""
    from cairn.notify.channel import NotificationChannel, NotificationMessage

    db = StateDatabase(tmp_path / "state.sqlite")
    db.upsert_monitor_strategy(
        name="st_sndk_open_mom_1m",
        strategy_type="open_momentum_intraday",
        enabled=True,
        period="1m",
        symbols=["SNDK.US"],
    )

    captured: list[NotificationMessage] = []

    class _CaptureChannel(NotificationChannel):
        name = "capture"
        channel_key = "capture"

        def render(self, message: NotificationMessage) -> NotificationMessage:
            return message

        async def deliver(self, rendered: object) -> bool:
            assert isinstance(rendered, NotificationMessage)
            captured.append(rendered)
            return True

    disp = SignalDispatcher([_CaptureChannel()], state_db=db, cooldown_seconds=0)
    raw_sig = Signal(
        signal_id="raw-1",
        strategy="st_sndk_open_mom_1m",
        symbol="SNDK.US",
        market=Market.US,
        period=Period.MIN_1,
        side=SignalSide.SELL,
        price=87.92,
        timestamp=datetime(2026, 12, 2, 15, 17, tzinfo=timezone.utc),
        reason="止损",
    )
    res = await disp.dispatch(raw_sig)
    assert res == {"capture": True}
    assert len(captured) == 1
    assert captured[0].strategy_name == "日内开盘动量（零隔夜）"


async def test_dispatcher_enriches_symbol_name_across_all_channels(tmp_path: Path) -> None:
    """SignalDispatcher must resolve symbol names from symbol_catalog / security_static and render them on every channel."""
    import json
    from io import StringIO

    from rich.console import Console

    from cairn.core.models import SecurityStatic
    from cairn.notify.cards import build_notification_card
    from cairn.notify.channel import NotificationChannel, NotificationKind, NotificationMessage
    from cairn.notify.dispatcher import ConsoleNotifier, FeishuWebhookNotifier, MacOSNotifier
    from cairn.notify.weixin_bot import render_weixin_notification_markdown

    db = StateDatabase(tmp_path / "state.sqlite")
    db.upsert_catalog_entries(
        [
            {"symbol": "MU.US", "market": "US", "name_zh": "美光科技", "name_en": "Micron Tech"},
        ]
    )
    db.upsert_static(
        SecurityStatic(
            symbol="GLD.US",
            market=Market.US,
            currency="USD",
            lot_size=1,
            name_zh="黄金 ETF - SPDR",
            name_en="SPDR Gold Shares",
        )
    )

    assert db.resolve_symbol_name("mu.us") == "美光科技"
    assert db.resolve_symbol_name("GLD.US") == "黄金 ETF - SPDR"
    assert db.resolve_symbol_name("UNKNOWN.US") == ""

    captured: list[NotificationMessage] = []

    class _CaptureChannel(NotificationChannel):
        name = "capture"
        channel_key = "capture"

        def render(self, message: NotificationMessage) -> NotificationMessage:
            return message

        async def deliver(self, rendered: object) -> bool:
            assert isinstance(rendered, NotificationMessage)
            captured.append(rendered)
            return True

    disp = SignalDispatcher([_CaptureChannel()], state_db=db, cooldown_seconds=0)
    sig_mu = Signal(
        signal_id="sig-mu-1",
        strategy="trend_pullback_swing",
        symbol="MU.US",
        market=Market.US,
        period=Period.DAY,
        side=SignalSide.BUY,
        price=739.65,
        timestamp=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc),
        reason="强势趋势回踩买入",
    )
    await disp.dispatch(sig_mu)
    assert len(captured) == 1
    msg = captured[0]
    assert msg.symbol_name == "美光科技"
    assert "MU.US 美光科技" in msg.title

    # 1. Feishu App Card 2.0 (title + summary + body field)
    card = build_notification_card(msg)
    assert "MU.US 美光科技" in card["header"]["title"]["content"]
    assert "MU.US 美光科技" in card["config"]["summary"]["content"]
    fields_div = next(el for el in card["body"]["elements"] if el.get("tag") == "div")
    assert "`MU.US` 美光科技" in json.dumps(fields_div, ensure_ascii=False)

    # 2. Feishu Webhook
    hook = FeishuWebhookNotifier("https://example.com/hook").render(msg, now_ts=1700000000)
    assert "MU.US 美光科技" in hook["card"]["header"]["title"]["content"]
    assert "`MU.US` 美光科技" in json.dumps(hook, ensure_ascii=False)

    # 3. Weixin Markdown (heading + table row)
    wx_md = render_weixin_notification_markdown(msg)
    assert "### 🟢 买入 / 加仓信号 · MU.US 美光科技" in wx_md
    assert "| 标的 | `MU.US 美光科技` (US) |" in wx_md

    # 4. macOS desktop notification
    mac_payload = MacOSNotifier().render(msg)
    assert "MU.US 美光科技" in mac_payload["title"]

    # 5. Console
    buf = StringIO()
    cn = ConsoleNotifier(Console(file=buf, force_terminal=False, width=120))
    cn.console.print(cn.render(msg))
    assert "MU.US 美光科技" in buf.getvalue()

    # 6. Snapshot fallback to security_static (GLD.US)
    sig_gld = Signal(
        signal_id="sig-gld-snap",
        strategy="gold_macro_all_weather",
        symbol="GLD.US",
        market=Market.US,
        period=Period.DAY,
        side=SignalSide.BUY,
        price=335.09,
        timestamp=datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc),
        reason="今日仓位维持 58% 无变动",
        target_weight=0.58,
    )
    await disp.dispatch_message(NotificationMessage.from_signal(sig_gld, kind=NotificationKind.SNAPSHOT), force=True)
    snap_msg = captured[-1]
    assert snap_msg.symbol_name == "黄金 ETF - SPDR"
    assert "GLD.US 黄金 ETF - SPDR" in snap_msg.title
    snap_card = build_notification_card(snap_msg)
    assert "GLD.US 黄金 ETF - SPDR" in snap_card["header"]["title"]["content"]



