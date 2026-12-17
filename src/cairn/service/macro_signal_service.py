"""Post-close D1 Macro All-Weather signal scanner (CN + US + Gold) and macOS launchd scheduler.

Reuses the exact same `BaseStrategy.on_bar(bar, ctx)` and `MarketDataStore` forward-adjusted
daily bars as backtest/compare across all daily macro strategies:
- `macro_all_weather` (CN Five-Pillar Macro All-Weather)
- `us_macro_all_weather` (US Treasury Five-Pillar Macro All-Weather)
- `gold_macro_all_weather` (Gold Five-Pillar Macro + VolBrake + Gemini Decision 1 Overlay)

Refreshes free public CN/US macro datasets incrementally, deduplicates emitted daily alerts per
`(strategy_type, symbol)`, and fans out BUY/SELL signals via `SignalDispatcher` (Feishu + Weixin).
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cairn.core.models import AdjustMode, Market, Period, Position, Signal, SignalSide, TradeSessionFilter
from cairn.data.cn_macro_free import refresh_cn_macro_free
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.tushare import MacroDataStore
from cairn.data.us_macro_free import refresh_fomc_statements_free, refresh_us_macro_free
from cairn.notify.channel import NotificationKind, NotificationMessage
from cairn.service.ai_service import AiService
from cairn.service.data_sync_service import DataSource, DataSyncService
from cairn.service.gold_radar_service import GoldRadarService
from cairn.service.runtime_manager import RuntimeManager
from cairn.strategy import create_strategy, get_strategy_display_name
from cairn.strategy.base import StrategyContext
from cairn.strategy.builtins.macro_all_weather import MacroAllWeatherStrategy

MACRO_SIGNAL_LAUNCHD_LABEL = "com.cairn.macro-signal"

SUPPORTED_DAILY_MACRO_STRATEGIES: tuple[str, ...] = (
    "macro_all_weather",
    "etf_flow_regime",
    "us_macro_all_weather",
    "gold_macro_all_weather",
)


def parse_watch_symbols(raw: str, *, default: tuple[str, ...] = ("159915.SZ",)) -> list[str]:
    items = [s.strip().upper() for s in raw.replace(";", ",").split(",") if s.strip()]
    return list(dict.fromkeys(items)) if items else list(default)


def evaluate_macro_strategy_symbol(
    *,
    strategy_type: str,
    symbol: str,
    store: MarketDataStore,
    macro_bundle: dict[str, Any],
    macro_store: MacroDataStore | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a supported daily macro strategy across full local forward-adjusted D1 history for `symbol`."""
    sym = symbol.upper().strip()
    stype = strategy_type.lower().strip()
    bars = store.load_bars(sym, Period.DAY, None, None, TradeSessionFilter.INTRADAY, AdjustMode.FORWARD)
    if not bars and sym.endswith(".US") and macro_store is not None:
        bars = macro_store.load_us_adj_day_bars(sym)
    if not bars:
        return {
            "strategy": stype,
            "symbol": sym,
            "ok": False,
            "error": f"本地暂无 {sym} 日线缓存",
            "signal": None,
        }

    ctx = StrategyContext(max_history=600, record_indicators=True)
    is_macro_strat = stype in SUPPORTED_DAILY_MACRO_STRATEGIES
    if stype == "etf_flow_regime":
        ctx.state["macro_csi300_ratio"] = macro_bundle
    elif is_macro_strat:
        ctx.state[stype] = macro_bundle
        if stype == "gold_macro_all_weather":
            ctx.state["us_macro_all_weather"] = macro_bundle
    pos = Position(symbol=sym, market=Market.from_symbol(sym), quantity=0, available_quantity=0)
    ctx.positions[sym] = pos
    strat = create_strategy(stype, name=stype, params=params or {})
    strat.on_init(ctx)

    tz = MARKET_TIMEZONES[Market.from_symbol(sym)]
    all_signals: list[Signal] = []
    latest_bar_signals: list[Signal] = []

    for idx, bar in enumerate(bars):
        ctx.push_bar(bar)
        emitted = strat.on_bar(bar, ctx)
        if emitted:
            all_signals.extend(emitted)
            if idx == len(bars) - 1:
                latest_bar_signals = emitted
            if not is_macro_strat:
                last_em = emitted[-1]
                if last_em.side == SignalSide.BUY:
                    pos.quantity = 100
                    pos.available_quantity = 100
                    pos.avg_cost = bar.close
                elif last_em.side == SignalSide.SELL:
                    pos.quantity = 0
                    pos.available_quantity = 0

    latest_bar = bars[-1]
    latest_date = latest_bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")

    state_prefix_map = {
        "macro_all_weather": f"_macro_aw_state:{stype}:{sym}",
        "etf_flow_regime": f"_etf_flow_state:{stype}:{sym}",
        "us_macro_all_weather": f"_us_macro_aw_state:{stype}:{sym}",
        "gold_macro_all_weather": f"_gold_macro_aw_state:{stype}:{sym}",
    }
    if is_macro_strat:
        st = ctx.state.get(state_prefix_map.get(stype, "")) or {}
        cur_weight_pct = round(float(st.get("last_weight", 0.0)) * 100.0, 1)
    else:
        cur_weight_pct = 100.0 if pos.quantity > 0 else 0.0
    latest_ind = {
        k: round(points[-1][1], 4)
        for k, points in ctx.get_indicator_series().items()
        if points
    }

    last_sig = all_signals[-1] if all_signals else None
    emitted_today = latest_bar_signals[-1] if latest_bar_signals else None

    return {
        "strategy": stype,
        "symbol": sym,
        "ok": True,
        "bars_count": len(bars),
        "latest_date": latest_date,
        "latest_close": round(latest_bar.close, 4),
        "target_weight_pct": cur_weight_pct,
        "indicators": latest_ind,
        "triggered_today": emitted_today is not None,
        "signal": emitted_today,
        "last_signal": (
            {
                "date": last_sig.timestamp.astimezone(tz).strftime("%Y-%m-%d"),
                "side": last_sig.side.value,
                "price": round(last_sig.price, 4),
                "target_weight_pct": round((last_sig.target_weight or 0.0) * 100.0, 1),
                "reason": last_sig.reason,
            }
            if last_sig is not None
            else None
        ),
    }


def evaluate_macro_all_weather_symbol(
    *,
    symbol: str,
    store: MarketDataStore,
    macro_bundle: dict[str, Any],
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run `MacroAllWeatherStrategy` across full local forward-adjusted D1 history for `symbol`."""
    return evaluate_macro_strategy_symbol(
        strategy_type="macro_all_weather",
        symbol=symbol,
        store=store,
        macro_bundle=macro_bundle,
        params=params,
    )


class MacroSignalService:
    """Orchestrates post-close D1 macro signal scanning (CN/US/Gold), dedup, notifications, and launchd."""

    def __init__(
        self,
        *,
        runtime_manager: RuntimeManager,
        data_sync_service: DataSyncService,
        state_db: StateDatabase,
        store: MarketDataStore,
        macro_store: MacroDataStore | None = None,
    ) -> None:
        self.runtime_manager = runtime_manager
        self.data_sync_service = data_sync_service
        self.state_db = state_db
        self.store = store
        self.macro_store = macro_store or MacroDataStore(store.data_dir, market_store=store)
        self.state_path = store.data_dir / "macro_signal_state.json"

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"dispatched": {}, "last_run_at": None, "last_results": []}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("dispatched", {})
                raw.setdefault("last_results", [])
                return raw
        except Exception:
            pass
        return {"dispatched": {}, "last_run_at": None, "last_results": []}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _active_db_macro_strategies(self) -> list[dict[str, Any]]:
        rows = self.runtime_manager.list_monitor_strategies()
        return [
            r
            for r in rows
            if r.get("enabled")
            and (
                str(r.get("type") or "").lower() in SUPPORTED_DAILY_MACRO_STRATEGIES
                or str(r.get("period") or "").lower() == Period.DAY.value
            )
            and r.get("symbols")
        ]

    def watch_symbols(self) -> list[str]:
        db_strats = self._active_db_macro_strategies()
        if db_strats:
            return list(dict.fromkeys(sym for st in db_strats for sym in st["symbols"]))
        s = self.runtime_manager.auth_service.settings
        return parse_watch_symbols(s.cairn_macro_watch_symbols)

    def get_status(self) -> dict[str, Any]:
        st = self._load_state()
        s = self.runtime_manager.auth_service.settings
        db_strats = self._active_db_macro_strategies()
        eff_buy_only = all(bool(r.get("buy_only")) for r in db_strats) if db_strats else bool(s.cairn_macro_buy_only)
        return {
            "watch_symbols": self.watch_symbols(),
            "buy_only": eff_buy_only,
            "last_run_at": st.get("last_run_at"),
            "last_macro_refresh": st.get("last_macro_refresh"),
            "last_results": st.get("last_results") or [],
            "schedule": self.get_schedule_status(),
        }

    async def run_scan(
        self,
        *,
        symbols: list[str] | None = None,
        strategy_type: str | None = None,
        markets: list[str] | None = None,
        sync_data: bool = True,
        refresh_macro: bool = True,
        notify: bool = True,
        force_notify: bool = False,
        buy_only: bool | None = None,
    ) -> dict[str, Any]:
        """Refresh latest D1 bars + free CN/US macro data, evaluate macro strategies, and dispatch alerts."""
        s = self.runtime_manager.auth_service.settings
        db_strats = self._active_db_macro_strategies()
        market_filter = {m.strip().upper() for m in (markets or []) if m.strip()} or None

        # Build evaluation jobs: (strategy_instance_name, strategy_type, sym, params, buy_only, target_channels)
        jobs: list[tuple[str, str, str, dict[str, Any], bool, list[str] | None]] = []
        if symbols:
            eff_stype = (strategy_type or "macro_all_weather").lower().strip()
            eff_buy_only_default = bool(s.cairn_macro_buy_only) if buy_only is None else bool(buy_only)
            # Match DB strategy instance name if an active DB row monitors this (type, symbol)
            db_name_by_pair: dict[tuple[str, str], str] = {}
            for st_row in db_strats:
                r_type = str(st_row.get("type") or "").lower().strip()
                r_name = str(st_row.get("name") or "").strip()
                if r_type and r_name:
                    for r_sym in st_row.get("symbols") or []:
                        db_name_by_pair.setdefault((r_type, str(r_sym).strip().upper()), r_name)
            for raw in symbols:
                clean = raw.strip().upper()
                if clean:
                    if market_filter and Market.from_symbol(clean).value not in market_filter:
                        continue
                    inst_name = db_name_by_pair.get((eff_stype, clean), eff_stype)
                    jobs.append((inst_name, eff_stype, clean, {}, eff_buy_only_default, None))
        elif db_strats:
            seen_keys: set[tuple[str, str]] = set()
            for st_row in db_strats:
                row_name = str(st_row.get("name") or "").strip()
                row_stype = str(st_row.get("type") or "macro_all_weather").lower().strip()
                if not row_name:
                    row_name = row_stype
                if strategy_type and row_stype != strategy_type.lower().strip():
                    continue
                row_buy_only = bool(st_row.get("buy_only")) if buy_only is None else bool(buy_only)
                row_channels = list(st_row.get("channels") or []) or None
                row_params = dict(st_row.get("params") or {})
                for sym in st_row["symbols"]:
                    clean = str(sym).strip().upper()
                    if not clean:
                        continue
                    if market_filter and Market.from_symbol(clean).value not in market_filter:
                        continue
                    dedup_pair = (row_stype, clean)
                    if dedup_pair in seen_keys:
                        continue
                    seen_keys.add(dedup_pair)
                    jobs.append((row_name, row_stype, clean, row_params, row_buy_only, row_channels))
        else:
            eff_buy_only_default = bool(s.cairn_macro_buy_only) if buy_only is None else bool(buy_only)
            for sym in parse_watch_symbols(s.cairn_macro_watch_symbols):
                if market_filter and Market.from_symbol(sym).value not in market_filter:
                    continue
                jobs.append(("macro_all_weather", "macro_all_weather", sym, {}, eff_buy_only_default, None))

        eff_symbols = list(dict.fromkeys(j[2] for j in jobs))
        active_stypes = {j[1] for j in jobs}
        eff_buy_only = all(j[4] for j in jobs) if jobs else bool(s.cairn_macro_buy_only)

        macro_refresh: dict[str, Any] = {"skipped": not refresh_macro}
        if refresh_macro and active_stypes:
            macro_refresh = {}
            if "macro_all_weather" in active_stypes or "etf_flow_regime" in active_stypes:
                try:
                    macro_refresh["cn"] = await asyncio.to_thread(refresh_cn_macro_free, self.macro_store)
                except Exception as exc:
                    macro_refresh["cn"] = {"errors": {"refresh": str(exc)}}
                # Enrich CSI 300 float_mv, Top-4 ETF fund_share/fund_nav & SF_MONTH via Tushare when configured
                if getattr(self.data_sync_service, "is_tushare_configured", False):
                    try:
                        ts_res = await self.data_sync_service.refresh_macro_datasets(
                            scopes={"csi300"},
                            lookback_days=20,
                            include_daily_basic=False,
                            include_free=False,
                        )
                        macro_refresh["cn_tushare_csi300"] = ts_res.get("tushare")
                    except Exception as exc:
                        macro_refresh["cn_tushare_csi300"] = {"errors": {"refresh": str(exc)}}
            if "us_macro_all_weather" in active_stypes or "gold_macro_all_weather" in active_stypes:
                try:
                    us_ref = await asyncio.to_thread(refresh_us_macro_free, self.macro_store)
                    macro_refresh["us_fred"] = us_ref
                except Exception as exc:
                    macro_refresh["us_fred"] = {"errors": {"refresh": str(exc)}}
            if "gold_macro_all_weather" in active_stypes:
                try:
                    fomc_ref = await asyncio.to_thread(
                        refresh_fomc_statements_free,
                        self.macro_store,
                        include_historical=False,
                    )
                    macro_refresh["fomc_rss"] = fomc_ref
                    if fomc_ref.get("added", 0) > 0:
                        ai_svc = AiService.from_auth_service(self.runtime_manager.auth_service)
                        radar = GoldRadarService(
                            store=self.store,
                            macro_store=self.macro_store,
                            ai_service=ai_svc,
                        )
                        macro_refresh["fomc_decisions"] = await radar.score_unscored_fomc_statements()
                except Exception as exc:
                    macro_refresh["fomc_rss"] = {"errors": {"refresh": str(exc)}}

        sync_reports: dict[str, str] = {}
        if sync_data:
            now_utc = datetime.now(timezone.utc)
            start_dt = now_utc - timedelta(days=30)
            for sym in eff_symbols:
                try:
                    rep = await self.data_sync_service.sync_symbol(
                        symbol=sym,
                        period=Period.DAY,
                        start_dt=start_dt,
                        end_dt=now_utc,
                        source=DataSource.AUTO,
                        allow_interactive_oauth=False,
                        sync_metadata=True,
                    )
                    sync_note = f"{rep.source}:+{rep.fetched_bars}"
                    # Tushare post-close ETF/stock daily bars can lag until 16:30-18:00 CST.
                    # If Tushare returned 0 new bars and our latest cached bar is still behind
                    # today's post-close local date, fall back to Longbridge for today's close.
                    if rep.source == "tushare" and rep.fetched_bars == 0:
                        mkt = Market.from_symbol(sym)
                        tz = MARKET_TIMEZONES[mkt]
                        now_local = now_utc.astimezone(tz)
                        if now_local.weekday() < 5 and now_local.hour >= 15:
                            cov = self.state_db.get_sync_coverage(
                                sym, Period.DAY.value, TradeSessionFilter.INTRADAY.value
                            )
                            latest_cached_date = ""
                            if cov and cov.get("latest_ts"):
                                try:
                                    ts_dt = datetime.fromisoformat(str(cov["latest_ts"]))
                                    if ts_dt.tzinfo is None:
                                        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                                    latest_cached_date = ts_dt.astimezone(tz).strftime("%Y-%m-%d")
                                except Exception:
                                    latest_cached_date = ""
                            if latest_cached_date < now_local.strftime("%Y-%m-%d"):
                                try:
                                    lb_rep = await self.data_sync_service.sync_symbol(
                                        symbol=sym,
                                        period=Period.DAY,
                                        start_dt=now_utc - timedelta(days=10),
                                        end_dt=now_utc,
                                        force_refresh=True,
                                        source=DataSource.LONGBRIDGE,
                                        allow_interactive_oauth=False,
                                        sync_metadata=False,
                                    )
                                    sync_note = f"{sync_note}->longbridge:+{lb_rep.fetched_bars}"
                                except Exception:
                                    pass
                    sync_reports[sym] = sync_note
                except Exception as exc:
                    sync_reports[sym] = f"error:{exc}"

        bundles: dict[str, dict[str, Any]] = {}
        if "macro_all_weather" in active_stypes:
            bundles["macro_all_weather"] = await asyncio.to_thread(self.macro_store.get_macro_all_weather_bundle)
        if "etf_flow_regime" in active_stypes:
            bundles["etf_flow_regime"] = await asyncio.to_thread(self.macro_store.get_csi300_ratio_series_map)
        if "us_macro_all_weather" in active_stypes:
            bundles["us_macro_all_weather"] = await asyncio.to_thread(self.macro_store.get_us_macro_bundle)
        if "gold_macro_all_weather" in active_stypes:
            bundles["gold_macro_all_weather"] = await asyncio.to_thread(self.macro_store.get_gold_macro_bundle)

        state = self._load_state()
        dispatched_map: dict[str, str] = state.setdefault("dispatched", {})
        dispatcher = self.runtime_manager.build_dispatcher() if notify else None

        # Optional isolated PAPER order execution for non-CN D1 signals.
        # By default (`CAIRN_LEGACY_STRATEGIES_BROKER_EXEC=false`), record strictly to local SQLite
        # shadow ledger so legacy monitor_strategies never interfere with live paper campaign positions.
        paper_order_mgr = None
        if s.cairn_execution_mode.value == "paper":
            from cairn.core.models import ExecutionMode
            from cairn.execution.oms import OrderManager
            from cairn.execution.risk import RiskManager

            if not s.cairn_legacy_strategies_broker_exec:
                paper_order_mgr = OrderManager(
                    mode=ExecutionMode.PAPER,
                    risk_manager=RiskManager(),
                    state_db=self.state_db,
                    trade_ctx=None,
                    shadow_only=True,
                )
            elif (
                s.cairn_auth_mode.lower().strip() == "token"
                and s.longbridge_app_key
                and s.longbridge_app_secret
                and s.longbridge_access_token
            ):
                try:
                    from longbridge.openapi import AsyncTradeContext

                    paper_cfg, _ = await self.runtime_manager.auth_service.build_http_sdk_config(
                        execution_mode=ExecutionMode.PAPER,
                        allow_interactive_oauth=False,
                    )
                    paper_tctx = AsyncTradeContext.create(paper_cfg, loop_=asyncio.get_running_loop())
                    paper_order_mgr = OrderManager(
                        mode=ExecutionMode.PAPER,
                        risk_manager=RiskManager(),
                        state_db=self.state_db,
                        trade_ctx=paper_tctx,
                    )
                    await paper_order_mgr.verify_paper_channel()
                except Exception:
                    paper_order_mgr = None

        results_summary: list[dict[str, Any]] = []
        sent_count = 0
        ops_db: OpsLogDatabase | None = None

        for row_name, row_stype, sym, row_params, row_buy_only, row_channels in jobs:
            eval_res = await asyncio.to_thread(
                evaluate_macro_strategy_symbol,
                strategy_type=row_stype,
                symbol=sym,
                store=self.store,
                macro_bundle=bundles.get(row_stype) or {},
                macro_store=self.macro_store,
                params=row_params,
            )
            eval_res["strategy_name"] = row_name
            sig: Signal | None = eval_res.pop("signal", None)
            dispatched_outcomes: dict[str, bool] = {}
            notify_errors: dict[str, str] = {}
            any_delivered = False
            skipped_reason: str | None = None
            sym_name = self.runtime_manager._resolve_symbol_display_name(sym)

            if eval_res.get("ok") and notify and dispatcher is not None:
                signal_to_send = sig
                msg_kind = NotificationKind.SIGNAL
                if signal_to_send is None and force_notify:
                    msg_kind = NotificationKind.SNAPSHOT
                    latest_dt = datetime.now(timezone.utc)
                    w_pct = float(eval_res.get("target_weight_pct") or 0.0)
                    last_s = eval_res.get("last_signal") or {}
                    signal_to_send = Signal(
                        signal_id=f"{row_stype}_snapshot:{sym}:{int(latest_dt.timestamp())}",
                        strategy=row_stype,
                        strategy_display_name=get_strategy_display_name(row_stype),
                        symbol=sym,
                        market=Market.from_symbol(sym),
                        period=Period.DAY,
                        side=SignalSide.BUY if w_pct > 0 else SignalSide.SELL,
                        price=float(eval_res.get("latest_close") or 0.0),
                        timestamp=latest_dt,
                        reason=(
                            f"今日仓位维持 {w_pct:.0f}% 无变动（无需加仓或减仓）"
                            + (
                                f"；最近一次真实调仓信号：{last_s.get('date')} {last_s.get('side')} · {last_s.get('reason')}"
                                if last_s
                                else ""
                            )
                        ),
                        indicators=dict(eval_res.get("indicators") or {}),
                        target_weight=w_pct / 100.0,
                    )

                if signal_to_send is not None:
                    is_snapshot = msg_kind == NotificationKind.SNAPSHOT
                    if not is_snapshot and row_buy_only and signal_to_send.side != SignalSide.BUY:
                        skipped_reason = "buy_only_filtered"
                    else:
                        state_key = sym if row_stype == "macro_all_weather" else f"{row_stype}:{sym}"
                        dedup_key = (
                            f"{eval_res['latest_date']}:{signal_to_send.side.value}:"
                            f"{round((signal_to_send.target_weight or 0.0) * 100.0, 1)}"
                        )
                        if not is_snapshot and dispatched_map.get(state_key) == dedup_key:
                            skipped_reason = "already_dispatched_today"
                        else:
                            msg = NotificationMessage.from_signal(
                                signal_to_send,
                                kind=msg_kind,
                                symbol_name=sym_name,
                                target_channels=row_channels,
                                metadata={
                                    "strategy_instance": row_name,
                                    "strategy_type": row_stype,
                                },
                            )
                            dispatched_outcomes = await dispatcher.dispatch_message(msg, force=True)
                            notify_errors = dict(getattr(dispatcher, "last_errors", {}) or {})
                            attempted = {
                                k: v for k, v in dispatched_outcomes.items() if not k.startswith("_")
                            }
                            any_delivered = any(attempted.values())
                            failed_channels = {
                                k: notify_errors.get(k) or "deliver returned False"
                                for k, ok in attempted.items()
                                if not ok
                            }
                            if failed_channels:
                                if ops_db is None:
                                    ops_db = OpsLogDatabase(self.store.data_dir / "cairn_ops.sqlite")
                                for ch_name, err_msg in failed_channels.items():
                                    ops_db.safe_record_api_error(
                                        source="notify",
                                        endpoint=f"{ch_name}:macro_signal",
                                        error_type="NotifyDeliveryError",
                                        message=err_msg,
                                        context={
                                            "strategy": row_stype,
                                            "symbol": sym,
                                            "side": signal_to_send.side.value,
                                            "price": signal_to_send.price,
                                            "date": eval_res.get("latest_date"),
                                            "kind": msg_kind.value,
                                        },
                                    )
                            if not is_snapshot:
                                # Only lock dedup when at least one channel succeeded (or no channel was configured);
                                # if every attempted channel failed, keep it eligible for automatic retry on next run.
                                if any_delivered or not attempted:
                                    dispatched_map[state_key] = dedup_key
                                else:
                                    eval_res["delivery_failed"] = True
                                if paper_order_mgr is not None and Market.from_symbol(sym) != Market.CN:
                                    try:
                                        eval_res["paper_order"] = await paper_order_mgr.submit_signal(signal_to_send)
                                    except Exception as exc:
                                        eval_res["paper_order"] = {"accepted": False, "status": "ERROR", "reason": str(exc)}
                            if any_delivered:
                                sent_count += 1

            eval_res["sync"] = sync_reports.get(sym, "skipped")
            eval_res["notified"] = any_delivered
            eval_res["notify_outcomes"] = dispatched_outcomes
            if notify_errors:
                eval_res["notify_errors"] = notify_errors
            if skipped_reason:
                eval_res["skipped_reason"] = skipped_reason
            results_summary.append(eval_res)

        now_iso = datetime.now(timezone.utc).isoformat()
        state["last_run_at"] = now_iso
        state["last_macro_refresh"] = macro_refresh
        state["last_results"] = results_summary
        self._save_state(state)

        return {
            "ran_at": now_iso,
            "watch_symbols": eff_symbols,
            "buy_only": eff_buy_only,
            "macro_refresh": macro_refresh,
            "sent_count": sent_count,
            "results": results_summary,
        }

    # --- macOS launchd recurring schedules ---

    def _plist_path(self, label: str = MACRO_SIGNAL_LAUNCHD_LABEL) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"

    def _get_schedule_for_label(
        self,
        label: str,
        *,
        default_hour: int,
        default_minute: int,
        log_name: str,
    ) -> dict[str, Any]:
        plist_path = self._plist_path(label)
        installed = plist_path.exists()
        loaded = False
        hour = default_hour
        minute = default_minute
        if installed:
            try:
                data = plistlib.loads(plist_path.read_bytes())
                sci = data.get("StartCalendarInterval")
                if isinstance(sci, list) and sci:
                    hour = int(sci[0].get("Hour", hour))
                    minute = int(sci[0].get("Minute", minute))
                elif isinstance(sci, dict):
                    hour = int(sci.get("Hour", hour))
                    minute = int(sci.get("Minute", minute))
            except Exception:
                pass
            if platform.system() == "Darwin":
                res = subprocess.run(
                    ["launchctl", "list", label],
                    capture_output=True,
                    check=False,
                )
                loaded = res.returncode == 0
        return {
            "label": label,
            "installed": installed,
            "loaded": loaded,
            "hour": hour,
            "minute": minute,
            "plist_path": str(plist_path),
            "log_path": str(self.runtime_manager.auth_service.settings.cairn_logs_dir / log_name),
        }

    def get_schedule_status(self) -> dict[str, Any]:
        return self._get_schedule_for_label(
            MACRO_SIGNAL_LAUNCHD_LABEL,
            default_hour=16,
            default_minute=55,
            log_name="macro-signal.log",
        )

    def install_schedule(self, *, hour: int = 16, minute: int = 55) -> dict[str, Any]:
        """Install unified Mon-Fri post-close schedule scanning all enabled D1 macro strategies (CN + US/Gold)."""
        if platform.system() != "Darwin":
            raise RuntimeError("自动安装 launchd 定时任务仅支持 macOS")
        settings = self.runtime_manager.auth_service.settings
        settings.cairn_logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = settings.cairn_logs_dir / "macro-signal.log"

        cairn_bin = shutil.which("cairn") or str(Path(sys.executable).parent / "cairn")
        argv: list[str] = []
        if Path("/usr/bin/caffeinate").exists():
            argv.extend(["/usr/bin/caffeinate", "-i"])
        argv.extend([cairn_bin, "ops", "macro-signal"])

        intervals = [
            {"Weekday": wd, "Hour": int(hour), "Minute": int(minute)}
            for wd in (1, 2, 3, 4, 5)
        ]
        plist = {
            "Label": MACRO_SIGNAL_LAUNCHD_LABEL,
            "ProgramArguments": argv,
            "WorkingDirectory": str(settings.cairn_home),
            "EnvironmentVariables": {
                "CAIRN_HOME": str(settings.cairn_home),
                "HOME": str(Path.home()),
                "PATH": os.environ.get("PATH", "/Users/txr/.local/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"),
                "PYTHONUNBUFFERED": "1",
            },
            "StartCalendarInterval": intervals,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "KeepAlive": False,
            "RunAtLoad": False,
            "Nice": 10,
            "ProcessType": "Background",
        }
        plist_path = self._plist_path(MACRO_SIGNAL_LAUNCHD_LABEL)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(plistlib.dumps(plist))

        uid = str(os.getuid())
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{MACRO_SIGNAL_LAUNCHD_LABEL}"],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
            capture_output=True,
            check=False,
        )
        return self.get_schedule_status()

    def uninstall_schedule(self) -> dict[str, Any]:
        plist_path = self._plist_path(MACRO_SIGNAL_LAUNCHD_LABEL)
        if platform.system() == "Darwin":
            uid = str(os.getuid())
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{MACRO_SIGNAL_LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
        if plist_path.exists():
            plist_path.unlink()
        return self.get_schedule_status()
