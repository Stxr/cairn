"""FastAPI application serving Cairn research, backtest, grid search, cache, and live monitor APIs."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from longbridge.openapi import AsyncQuoteContext

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.grid import SUPPORTED_OBJECTIVES, run_parameter_grid
from cairn.backtest.metrics import BacktestResult
from cairn.backtest.portfolio import PortfolioAllocation, PortfolioBacktestEngine
from cairn.core.config import (
    CairnSettings,
    StrategiesConfig,
    UniverseConfig,
    load_settings,
    load_strategies_config,
    load_universe,
)
from cairn.core.errors import CairnDomainError
from cairn.core.models import AdjustMode, Bar, ExecutionMode, Market, Period, TradeSessionFilter
from cairn.data.catalog import suggest_symbols_online, sync_symbol_catalog
from cairn.data.jin10_mcp import (
    Jin10McpError,
    Jin10NotConfiguredError,
    Jin10QuotaExceededError,
)
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quality_audit import audit_market_data_store
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase, make_history_kline_limiter
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import HistorySyncer, SyncReport
from cairn.data.tushare import MacroDataStore
from cairn.live.daemon import DaemonManager, read_web_runtime
from cairn.service.ai_service import AiService, evaluate_ai_analyses_history
from cairn.service.auth_service import AuthService
from cairn.service.backup_service import BackupService
from cairn.service.data_sync_service import DataSource, DataSyncService
from cairn.service.global_market_service import GlobalMarketService
from cairn.service.gold_radar_service import GoldRadarService
from cairn.service.jin10_service import DEFAULT_MACRO_QUOTE_CODES, Jin10Service
from cairn.service.macro_signal_service import MacroSignalService
from cairn.service.news_service import NewsService
from cairn.service.ops_service import OpsService
from cairn.service.runtime_manager import RuntimeManager
from cairn.service.watchlist_service import WatchlistService
from cairn.strategy import STRATEGY_REGISTRY, create_strategy, list_strategy_metadata
from cairn.strategy.indicators import compute_common_indicators
from cairn.web.schemas import (
    AiAnalyzeRequest,
    AiConfigUpdateRequest,
    BacktestBatchRequest,
    BacktestCompareStrategiesRequest,
    BacktestRunRequest,
    BackupRunRequest,
    BackupScheduleRequest,
    CatalogSyncRequest,
    ChannelToggleRequest,
    ConnectionPrefsRequest,
    FeishuChannelConfigRequest,
    FeishuTargetUpsertRequest,
    GlobalFavoritesUpdateRequest,
    GridSearchRequest,
    Jin10ConfigUpdateRequest,
    MacroSignalConfigRequest,
    MacroSignalRunRequest,
    MacroSignalScheduleRequest,
    MonitorStartRequest,
    MonitorStrategyUpsertRequest,
    NotifyTestRequest,
    OAuthStartRequest,
    OpsRepairGapsRequest,
    OpsScheduleRequest,
    OpsSyncDailyRequest,
    PortfolioBacktestRequest,
    QuotaSeedRequest,
    SyncRequest,
    TokenConfigRequest,
    TushareConfigUpdateRequest,
    WatchlistAddRequest,
    WatchlistBatchAddRequest,
    WatchlistBatchRemoveRequest,
    WeixinQrStartRequest,
    WeixinVerifyCodeRequest,
)


COMPARE_METRICS: tuple[str, ...] = (
    "sharpe_ratio",
    "total_return_pct",
    "alpha_pct",
    "calmar_ratio",
    "sortino_ratio",
    "win_rate_pct",
    "profit_factor",
    "max_drawdown_pct",
)


def _rank_backtest_summaries(summaries: list[dict[str, Any]], metric: str) -> str:
    """Sort serialized backtest summary dicts in-place by metric (ascending for drawdown, descending otherwise)."""
    eff_metric = metric.strip().lower() if metric else "sharpe_ratio"
    if eff_metric not in COMPARE_METRICS:
        eff_metric = "sharpe_ratio"
    reverse = eff_metric != "max_drawdown_pct"
    summaries.sort(
        key=lambda row: (
            float(row.get(eff_metric, 0.0) or 0.0),
            float(row.get("sharpe_ratio", 0.0) or 0.0),
            float(row.get("total_return_pct", 0.0) or 0.0),
        ),
        reverse=reverse,
    )
    for idx, row in enumerate(summaries, start=1):
        row["rank"] = idx
    return eff_metric


def _default_dist_dir() -> Path:
    # src/cairn/web/app.py -> repo root -> web/dist
    return Path(__file__).resolve().parents[3] / "web" / "dist"


def _safe_validate_params(strat_cls: type[Any], params: dict[str, Any]) -> bool:
    """Safely validate strategy params, treating malformed types/values as invalid (400) rather than 500."""
    try:
        return bool(strat_cls.validate_params(params))
    except (TypeError, ValueError):
        return False


def _parse_date_bounds(
    start: str | None,
    end: str | None,
    days: int | None,
    latest_cached_iso: str | None = None,
) -> tuple[datetime | None, datetime | None]:
    end_dt: datetime | None = None
    start_dt: datetime | None = None

    if end:
        try:
            end_dt = datetime.fromisoformat(f"{end[:10]}T23:59:59+00:00")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"无效结束日期格式（需要 YYYY-MM-DD）: {end}") from exc
    if start:
        try:
            start_dt = datetime.fromisoformat(f"{start[:10]}T00:00:00+00:00")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"无效开始日期格式（需要 YYYY-MM-DD）: {start}") from exc
    elif days is not None:
        anchor = end_dt
        if anchor is None and latest_cached_iso:
            try:
                anchor = datetime.fromisoformat(latest_cached_iso)
                if anchor.tzinfo is None:
                    anchor = anchor.replace(tzinfo=timezone.utc)
            except ValueError:
                anchor = datetime.now(timezone.utc)
        if anchor is None:
            anchor = datetime.now(timezone.utc)
        start_dt = anchor - timedelta(days=days)
    return start_dt, end_dt


def _serialize_bar(bar: Bar) -> dict[str, Any]:
    return {
        "time": int(bar.timestamp.timestamp()),
        "timestamp": bar.timestamp.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "turnover": bar.turnover,
        "session": bar.session,
    }


def _downsample_equity(points: list[dict[str, Any]], max_points: int = 2500) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    stride = max(len(points) // max_points, 1)
    sampled = points[::stride]
    if sampled[-1] is not points[-1]:
        sampled.append(points[-1])
    return sampled


def _serialize_backtest_result(
    res: BacktestResult,
    *,
    bars: list[Bar] | None = None,
    params: dict[str, Any] | None = None,
    include_series: bool = True,
) -> dict[str, Any]:
    tz_name = str(MARKET_TIMEZONES[res.market])
    summary = {
        "symbol": res.symbol,
        "market": res.market.value,
        "timezone": tz_name,
        "period": res.period.value,
        "strategy_name": res.strategy_name,
        "params": params or {},
        "initial_capital": res.initial_capital,
        "position_pct": res.position_pct,
        "cash_yield_annual": res.cash_yield_annual,
        "final_equity": res.final_equity,
        "total_return_pct": res.total_return_pct,
        "buy_hold_return_pct": res.buy_hold_return_pct,
        "alpha_pct": round(res.total_return_pct - res.buy_hold_return_pct, 2),
        "annualized_return_pct": res.annualized_return_pct,
        "sharpe_ratio": res.sharpe_ratio,
        "sortino_ratio": res.sortino_ratio,
        "calmar_ratio": res.calmar_ratio,
        "max_drawdown_pct": res.max_drawdown_pct,
        "total_trades": res.total_trades,
        "closed_round_trips": res.closed_round_trips,
        "win_rate_pct": res.win_rate_pct,
        "profit_factor": res.profit_factor,
        "total_fees": res.total_fees,
        "total_commission": res.total_commission,
        "total_stamp_duty": res.total_stamp_duty,
        "total_slippage": res.total_slippage,
        "bars_count": res.bars_count,
        "rejected_orders": res.rejected_orders,
        "start_ts": res.start_ts.isoformat() if res.start_ts else None,
        "end_ts": res.end_ts.isoformat() if res.end_ts else None,
    }
    if not include_series:
        return summary

    eq_points = [
        {
            "time": int(p.timestamp.timestamp()),
            "timestamp": p.timestamp.isoformat(),
            "equity": round(p.equity, 2),
            "benchmark_equity": round(p.benchmark_equity, 2),
            "drawdown_pct": round(p.drawdown_pct, 3),
        }
        for p in res.equity_curve
    ]

    fills = [
        {
            "fill_id": f.fill_id,
            "symbol": f.symbol,
            "time": int(f.timestamp.timestamp()),
            "timestamp": f.timestamp.isoformat(),
            "side": f.side.value,
            "quantity": f.quantity,
            "price": round(f.price, 4),
            "commission": round(f.commission, 2),
            "stamp_duty": round(f.stamp_duty, 2),
            "slippage_cost": round(f.slippage_cost, 2),
            "total_fee": round(f.total_fee, 2),
            "reason": f.reason,
        }
        for f in res.fills
    ]

    round_trips = [
        {
            "entry_time": int(rt.entry_ts.timestamp()),
            "exit_time": int(rt.exit_ts.timestamp()),
            "entry_ts": rt.entry_ts.isoformat(),
            "exit_ts": rt.exit_ts.isoformat(),
            "entry_price": rt.entry_price,
            "exit_price": rt.exit_price,
            "quantity": rt.quantity,
            "pnl": rt.pnl,
            "return_pct": rt.return_pct,
            "holding_minutes": rt.holding_minutes,
            "fees": rt.fees,
            "entry_reason": rt.entry_reason,
            "exit_reason": rt.exit_reason,
        }
        for rt in res.round_trips
    ]

    indicators = {
        name: {
            "pane": res.indicator_panes.get(name, "sub"),
            "points": [{"time": int(ts.timestamp()), "value": val} for ts, val in series],
        }
        for name, series in res.indicator_series.items()
    }

    payload: dict[str, Any] = {
        "summary": summary,
        "equity_curve": _downsample_equity(eq_points),
        "daily_returns": [asdict(d) for d in res.daily_returns],
        "fills": fills,
        "round_trips": round_trips,
        "indicators": indicators,
    }
    if bars is not None:
        payload["bars"] = [_serialize_bar(b) for b in bars]
    return payload


def _safe_load_universe(path: Path) -> UniverseConfig:
    if path.exists():
        try:
            return load_universe(path)
        except Exception:
            pass
    return UniverseConfig()


def _safe_load_strategies(path: Path) -> StrategiesConfig:
    if path.exists():
        try:
            return load_strategies_config(path)
        except Exception:
            pass
    return StrategiesConfig()


def create_app(
    *,
    settings: CairnSettings | None = None,
    state_db: StateDatabase | None = None,
    store: MarketDataStore | None = None,
    universe_path: Path | None = None,
    strategies_path: Path | None = None,
    env_path: Path | None = None,
    dist_dir: Path | None = None,
    auth_service: AuthService | None = None,
    runtime_manager: RuntimeManager | None = None,
    news_service: NewsService | None = None,
    ai_service: AiService | None = None,
    global_market_service: GlobalMarketService | None = None,
    jin10_service: Jin10Service | None = None,
    backup_service: BackupService | None = None,
    data_sync_service: DataSyncService | None = None,
    ops_log_db: OpsLogDatabase | None = None,
    syncer_factory: Callable[[], Awaitable[HistorySyncer]] | None = None,
    auto_start_monitor: bool = False,
    auto_monitor_mode: ExecutionMode = ExecutionMode.SIGNAL_ONLY,
) -> FastAPI:
    """Create and wire the Cairn FastAPI web application."""
    cfg = settings or load_settings()
    cfg.ensure_dirs()
    eff_universe_path = universe_path if universe_path is not None else cfg.universe_file
    eff_strategies_path = strategies_path if strategies_path is not None else cfg.strategies_file
    eff_env_path = env_path if env_path is not None else cfg.env_file_path
    db = state_db or StateDatabase(cfg.cairn_data_dir / "cairn_state.sqlite")
    ops_db = ops_log_db or OpsLogDatabase(cfg.cairn_data_dir / "cairn_ops.sqlite")
    data_store = store or MarketDataStore(cfg.cairn_data_dir, db)
    macro_store = MacroDataStore(cfg.cairn_data_dir, market_store=data_store)
    static_dist = dist_dir if dist_dir is not None else _default_dist_dir()

    data_sync_holder: dict[str, DataSyncService | None] = {"instance": None}
    news_svc_holder: dict[str, NewsService | None] = {"instance": None}
    jin10_svc_holder: dict[str, Jin10Service | None] = {"instance": None}

    def _reset_syncer() -> None:
        if data_sync_holder["instance"] is not None:
            data_sync_holder["instance"].reset_clients()
        if news_svc_holder["instance"] is not None:
            news_svc_holder["instance"].reset_clients()
        if jin10_svc_holder["instance"] is not None:
            jin10_svc_holder["instance"].reset_clients()

    auth_svc = auth_service or AuthService(
        settings=cfg,
        state_db=db,
        store=data_store,
        env_path=eff_env_path,
        on_credentials_changed=_reset_syncer,
    )
    if auth_service is not None:
        prev_cb = auth_svc._on_credentials_changed

        def _chained_reset() -> None:
            _reset_syncer()
            if prev_cb is not None:
                prev_cb()

        auth_svc._on_credentials_changed = _chained_reset

    news_svc = news_service or NewsService(
        auth_service=auth_svc,
        temp_history_cache_path=cfg.cairn_data_dir / "cache" / "market_temp_history.json",
    )
    news_svc_holder["instance"] = news_svc
    jin10_svc = jin10_service or Jin10Service(
        auth_service=auth_svc,
        state_db=db,
        ops_log=ops_db,
    )
    jin10_svc_holder["instance"] = jin10_svc
    ai_svc = ai_service or AiService.from_auth_service(auth_svc)
    gold_radar_svc = GoldRadarService(
        store=data_store,
        macro_store=macro_store,
        ai_service=ai_svc,
        jin10_service=jin10_svc,
    )
    global_mkt_svc = global_market_service or GlobalMarketService(
        cache_path=cfg.cairn_data_dir / "cache" / "global_markets_cache.json",
        ops_log=ops_db,
        jin10_service=jin10_svc,
    )
    if global_market_service is not None:
        if global_mkt_svc._ops_log is None:
            global_mkt_svc._ops_log = ops_db
        if global_mkt_svc._jin10_service is None:
            global_mkt_svc._jin10_service = jin10_svc
    watchlist_svc = WatchlistService(universe_path=eff_universe_path, state_db=db)
    backup_svc = backup_service or BackupService(cfg)
    data_sync_svc = data_sync_service or DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=data_store,
        macro_store=macro_store,
        ops_db=ops_db,
        universe_path=eff_universe_path,
        syncer_factory=syncer_factory,
    )
    data_sync_holder["instance"] = data_sync_svc
    ops_svc = OpsService(
        settings=cfg,
        auth_service=auth_svc,
        state_db=db,
        store=data_store,
        ops_db=ops_db,
        data_sync_service=data_sync_svc,
    )
    daemon_mgr = DaemonManager(
        state_file=cfg.cairn_data_dir / "daemon.json",
        log_file=cfg.cairn_logs_dir / "cairn-daemon.log",
        work_dir=cfg.cairn_home,
    )
    ops_bg_tasks: dict[str, asyncio.Task[Any]] = {}

    runtime_mgr = runtime_manager or RuntimeManager(
        auth_service=auth_svc,
        state_db=db,
        store=data_store,
        universe_path=eff_universe_path,
        strategies_path=eff_strategies_path,
        ai_service=ai_svc,
        watchlist_service=watchlist_svc,
        backup_service=backup_svc,
    )
    if runtime_manager is not None and ai_service is not None:
        runtime_mgr.ai_service = ai_svc
    if runtime_manager is not None:
        runtime_mgr.watchlist_service = watchlist_svc
        runtime_mgr.backup_service = backup_svc

    macro_signal_svc = MacroSignalService(
        runtime_manager=runtime_mgr,
        data_sync_service=data_sync_svc,
        state_db=db,
        store=data_store,
        macro_store=macro_store,
    )

    async def _get_syncer() -> HistorySyncer:
        return await data_sync_svc.get_longbridge_syncer(allow_interactive_oauth=False)

    async def _sync_symbol_now(
        symbol: str,
        period: Period,
        session: TradeSessionFilter,
        start_dt: datetime | None,
        end_dt: datetime | None,
        force_refresh: bool = False,
        source: DataSource = DataSource.AUTO,
    ) -> SyncReport:
        return await data_sync_svc.sync_symbol(
            symbol=symbol,
            period=period,
            session=session,
            start_dt=start_dt,
            end_dt=end_dt,
            force_refresh=force_refresh,
            source=source,
            allow_interactive_oauth=False,
            sync_metadata=True,
        )

    async def _load_or_auto_sync_bars(
        *,
        symbol: str,
        period: Period,
        session: TradeSessionFilter,
        adjust: AdjustMode,
        start: str | None,
        end: str | None,
        days: int | None,
        auto_sync: bool,
        refresh_latest: bool = False,
    ) -> tuple[list[Bar], dict[str, Any] | None]:
        cov = db.get_sync_coverage(symbol, period.value, session.value)
        start_dt, end_dt = _parse_date_bounds(
            start, end, days, latest_cached_iso=cov["latest_ts"] if cov else None
        )
        bars = await asyncio.to_thread(
            data_store.load_bars, symbol, period, start_dt, end_dt, session, adjust
        )
        if bars and not refresh_latest:
            return bars, None

        if not bars and not auto_sync and not refresh_latest:
            raise HTTPException(
                status_code=404,
                detail=f"本地缓存暂无 {symbol} ({period.value}/{session.value}) 数据，请开启「缓存缺失时自动拉取」或在「缓存与配额」页一键同步。",
            )

        # Cache miss or explicit tail refresh -> pull via HTTP DataSyncService (quota & rate-limit protected)
        now_utc = datetime.now(timezone.utc)
        if bars and refresh_latest and cov and cov.get("latest_ts"):
            # Lightweight tail-only sync from slightly before latest_ts up to now (avoids re-backfilling head history)
            try:
                cached_latest = datetime.fromisoformat(cov["latest_ts"]).astimezone(timezone.utc)
            except ValueError:
                cached_latest = now_utc - timedelta(days=7)
            overlap = timedelta(days=5) if period == Period.DAY else timedelta(days=2)
            sync_start: datetime | None = cached_latest - overlap
            sync_end: datetime | None = now_utc
        else:
            sync_start, sync_end = _parse_date_bounds(start, end, days, latest_cached_iso=None)
            if refresh_latest:
                sync_end = now_utc

        try:
            rep = await _sync_symbol_now(
                symbol=symbol,
                period=period,
                session=session,
                start_dt=sync_start,
                end_dt=sync_end,
                force_refresh=False,
            )
        except CairnDomainError as exc:
            if bars and refresh_latest:
                return bars, {
                    "synced": False,
                    "cache_hit_only": True,
                    "fetched_bars": 0,
                    "total_cached_bars": len(bars),
                    "api_calls": 0,
                    "new_quota_consumed": False,
                    "note": f"未同步最新数据（沿用本地缓存）：{exc}",
                }
            raise
        except QuotaBudgetExceededError as exc:
            if bars and refresh_latest:
                return bars, {
                    "synced": False,
                    "cache_hit_only": True,
                    "fetched_bars": 0,
                    "total_cached_bars": len(bars),
                    "api_calls": 0,
                    "new_quota_consumed": False,
                    "note": f"配额保护已跳过同步（沿用本地缓存）：{exc}",
                }
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            if bars and refresh_latest:
                return bars, {
                    "synced": False,
                    "cache_hit_only": True,
                    "fetched_bars": 0,
                    "total_cached_bars": len(bars),
                    "api_calls": 0,
                    "new_quota_consumed": False,
                    "note": f"同步最新失败（沿用本地缓存）：{exc}",
                }
            raise HTTPException(
                status_code=503,
                detail=f"本地缓存暂无 {symbol} ({period.value}/{session.value})，且自动从 Longbridge 同步失败：{exc}",
            ) from exc

        # Re-read from local Parquet cache after sync
        cov_after = db.get_sync_coverage(symbol, period.value, session.value)
        start_after, end_after = _parse_date_bounds(
            start, end, days, latest_cached_iso=cov_after["latest_ts"] if cov_after else None
        )
        bars_after = await asyncio.to_thread(
            data_store.load_bars, symbol, period, start_after, end_after, session, adjust
        )
        if bars_after:
            bars = bars_after
        sync_info = {
            "synced": bool(rep.fetched_bars > 0 or not rep.cache_hit_only),
            "cache_hit_only": bool(rep.cache_hit_only),
            "fetched_bars": rep.fetched_bars,
            "total_cached_bars": rep.total_cached_bars,
            "api_calls": rep.api_calls,
            "new_quota_consumed": rep.new_quota_consumed,
            "note": rep.note,
        }
        if not bars:
            raise HTTPException(
                status_code=404,
                detail=f"已向 Longbridge 发起自动同步，但区间内未返回 {symbol} ({period.value}/{session.value}) K 线数据（可能非交易时段或代码无历史数据）",
            )
        return bars, sync_info

    shutdown_event = asyncio.Event()
    shutdown_loop: dict[str, asyncio.AbstractEventLoop | None] = {"loop": None}

    def _signal_shutdown() -> None:
        loop = shutdown_loop["loop"]
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(shutdown_event.set)
        else:
            shutdown_event.set()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        shutdown_loop["loop"] = asyncio.get_running_loop()
        try:
            ops_db.prune_old_errors()
        except Exception:
            pass
        if cfg.cairn_weixin_enabled and runtime_mgr.weixin_bot.get_account().is_connected:
            try:
                await runtime_mgr.start_weixin_bot()
            except Exception as exc:
                runtime_mgr._emit_status_event("warning", f"微信后台长轮询自启跳过: {exc}")
        if auto_start_monitor:
            try:
                await runtime_mgr.start_monitor(
                    mode=auto_monitor_mode,
                    start_feishu_ws=cfg.cairn_feishu_ws_enabled,
                    source="daemon",
                    allow_interactive_oauth=False,
                )
            except Exception as exc:
                runtime_mgr._emit_status_event(
                    "warning",
                    f"后台自动启动实时监控已跳过（Web 工作台正常可用，可在页面完成授权后启动）: {exc}",
                )
        # Ensure Feishu WebSocket command bot starts independently even when QuoteHub
        # is skipped (e.g., when only D1 macro strategies are enabled).
        if (
            cfg.cairn_feishu_ws_enabled
            and cfg.cairn_feishu_app_id.strip()
            and cfg.cairn_feishu_app_secret.strip()
            and runtime_mgr._ws_bot is None
        ):
            try:
                await runtime_mgr.start_feishu_bot(
                    execution_mode=auto_monitor_mode,
                    allow_interactive_oauth=False,
                )
            except Exception as exc:
                runtime_mgr._emit_status_event("warning", f"飞书 WebSocket 机器人自启跳过: {exc}")
        try:
            yield
        finally:
            shutdown_event.set()
            if hasattr(global_mkt_svc, "aclose"):
                await global_mkt_svc.aclose()
            if hasattr(news_svc, "aclose"):
                await news_svc.aclose()
            await runtime_mgr.shutdown()
            await auth_svc.cancel_oauth_flow()

    app = FastAPI(
        title="Cairn（叠石量化）Web Workbench API",
        version="0.2.0",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=_lifespan,
    )
    app.state.shutdown_event = shutdown_event
    app.state.signal_shutdown = _signal_shutdown

    @app.exception_handler(CairnDomainError)
    async def _domain_error_handler(_request: Request, exc: CairnDomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.middleware("http")
    async def _record_api_5xx_errors(request: Request, call_next):
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        t0 = time.monotonic()
        try:
            response = await call_next(request)
        except Exception as exc:
            ops_db.safe_record_api_error(
                source="web_api",
                endpoint=request.url.path,
                method=request.method,
                status_code=500,
                error_type=type(exc).__name__,
                message=str(exc),
                context={"query": str(request.url.query)},
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
            raise
        if response.status_code >= 500:
            ops_db.safe_record_api_error(
                source="web_api",
                endpoint=request.url.path,
                method=request.method,
                status_code=response.status_code,
                error_type="HTTP5xx",
                message=f"HTTP {response.status_code} on {request.method} {request.url.path}",
                context={"query": str(request.url.query)},
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return response
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ],
        allow_origin_regex=r"^https?://(10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+|192\.168\.\d+\.\d+):(5173|4173)$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _build_cache_items() -> list[dict[str, Any]]:
        uni = _safe_load_universe(eff_universe_path)
        uni_names: dict[str, str] = {}
        for _, grp in uni.markets.items():
            for entry in grp.symbols:
                if entry.name:
                    uni_names[entry.symbol.upper()] = entry.name

        statics = {s.symbol.upper(): s for s in db.list_all_statics()}
        rows = db.list_sync_coverage()
        catalog_names = db.lookup_catalog_names([r["symbol"].upper() for r in rows])
        items: list[dict[str, Any]] = []
        for r in rows:
            sym = r["symbol"].upper()
            try:
                mkt = Market.from_symbol(sym).value
            except ValueError:
                mkt = "UNKNOWN"
            st = statics.get(sym)
            name = (
                (st.name_zh or uni_names.get(sym, "") or catalog_names.get(sym, "") or st.name_en)
                if st
                else (uni_names.get(sym, "") or catalog_names.get(sym, ""))
            )
            items.append(
                {
                    "symbol": sym,
                    "market": mkt,
                    "name": name,
                    "currency": st.currency if st else ("CNY" if mkt == "CN" else "USD" if mkt == "US" else "HKD"),
                    "lot_size": st.lot_size if st else (100 if mkt == "CN" else 1),
                    "period": r["period"],
                    "session": r["session"],
                    "bar_count": int(r["bar_count"]),
                    "earliest_ts": r["earliest_ts"],
                    "latest_ts": r["latest_ts"],
                    "history_floor_date": r["history_floor_date"],
                    "updated_at": r["updated_at"],
                }
            )
        return items

    def _build_monitor_snapshot(signal_limit: int = 100, order_limit: int = 100) -> dict[str, Any]:
        uni = _safe_load_universe(eff_universe_path)
        strat_cfg = _safe_load_strategies(eff_strategies_path)
        coverage_rows = db.list_sync_coverage()
        statics = {s.symbol.upper(): s for s in db.list_all_statics()}

        # Index best (prefer 1m, else any) coverage per symbol
        cov_by_sym: dict[str, dict[str, Any]] = {}
        for r in coverage_rows:
            sym = r["symbol"].upper()
            prev = cov_by_sym.get(sym)
            if prev is None or (r["period"] == "1m" and prev["period"] != "1m"):
                cov_by_sym[sym] = r

        watchlist: list[dict[str, Any]] = []
        for market, group in uni.markets.items():
            for entry in group.symbols:
                sym = entry.symbol.upper()
                cov = cov_by_sym.get(sym)
                st = statics.get(sym)
                latest_close: float | None = None
                latest_bar_ts: str | None = cov["latest_ts"] if cov else None
                if cov:
                    try:
                        tail_df = data_store.load_bars_df(
                            sym,
                            Period(cov["period"]),
                            session=TradeSessionFilter(cov["session"]),
                            adjust=AdjustMode.NONE,
                        )
                        if not tail_df.is_empty():
                            last_row = tail_df.tail(1).to_dicts()[0]
                            latest_close = round(float(last_row["close"]), 4)
                            latest_bar_ts = last_row["timestamp"].isoformat()
                    except Exception:
                        pass

                effective_exec = "signal_only" if market == Market.CN else (
                    "signal_only" if cfg.cairn_execution_mode.value == "signal_only" else group.execution
                )
                watchlist.append(
                    {
                        "symbol": sym,
                        "name": entry.name or (st.name_zh or st.name_en if st else ""),
                        "market": market.value,
                        "session": (entry.session or group.session).value,
                        "tradeable": entry.tradeable and market != Market.CN,
                        "execution_guard": effective_exec,
                        "cn_hard_locked": market == Market.CN,
                        "cached_period": cov["period"] if cov else None,
                        "bar_count": int(cov["bar_count"]) if cov else 0,
                        "latest_bar_ts": latest_bar_ts,
                        "latest_close": latest_close,
                    }
                )

        signals = db.list_signals(limit=signal_limit)
        orders = db.list_orders(limit=order_limit)
        sig_summary = db.get_signal_summary()
        quota_rows = db.get_month_symbols()

        s = auth_svc.settings
        return {
            "server_time": datetime.now(timezone.utc).isoformat(),
            "execution_mode": s.cairn_execution_mode.value,
            "cn_hard_locked": True,
            "auth_mode": s.cairn_auth_mode,
            "auth": auth_svc.get_status(),
            "runtime": runtime_mgr.get_status(),
            "feishu": {
                "app_configured": bool(s.cairn_feishu_app_id.strip() and s.cairn_feishu_app_secret.strip()),
                "ws_enabled": bool(s.cairn_feishu_ws_enabled),
                "webhook_configured": bool(s.cairn_feishu_webhook_url.strip()),
                "cooldown_seconds": s.cairn_signal_cooldown_seconds,
            },
            "quota": {
                "month": db.current_month_key(),
                "used": len(quota_rows),
                "budget": s.cairn_monthly_quota_budget,
            },
            "watchlist": watchlist,
            "channels": runtime_mgr.list_channels_status(),
            "feishu_targets": runtime_mgr.list_feishu_targets(),
            "strategies": runtime_mgr.list_monitor_strategies(),
            "macro_signal": macro_signal_svc.get_status(),
            "summary": sig_summary,
            "signals": signals,
            "orders": orders,
        }

    # --- API Routes ---

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "cairn-web",
            "server_time": datetime.now(timezone.utc).isoformat(),
            "execution_mode": auth_svc.settings.cairn_execution_mode.value,
            "cn_hard_locked": True,
            "auth_ready": auth_svc.get_status()["ready"],
        }

    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        s = auth_svc.settings
        cache_items = _build_cache_items()
        quota_rows = db.get_month_symbols()
        sig_summary = db.get_signal_summary()
        strat_cfg = _safe_load_strategies(eff_strategies_path)
        disk_mb = round(data_store.disk_usage_bytes() / (1024 * 1024), 2)
        total_bars = sum(item["bar_count"] for item in cache_items)
        unique_symbols = sorted({item["symbol"] for item in cache_items})
        return {
            "server_time": datetime.now(timezone.utc).isoformat(),
            "execution_mode": s.cairn_execution_mode.value,
            "cn_hard_locked": True,
            "auth": auth_svc.get_status(),
            "runtime": {
                "monitor_running": runtime_mgr.get_status()["monitor_running"],
                "feishu_ws_running": runtime_mgr.get_status()["feishu_ws_running"],
                "external_monitor": runtime_mgr.get_status()["external_monitor"],
            },
            "cached_series_count": len(cache_items),
            "cached_symbols_count": len(unique_symbols),
            "total_bars": total_bars,
            "disk_usage_mb": disk_mb,
            "quota": {
                "month": db.current_month_key(),
                "used": len(quota_rows),
                "budget": s.cairn_monthly_quota_budget,
            },
            "active_strategies": sum(1 for st in strat_cfg.strategies if st.enabled),
            "total_strategies": len(strat_cfg.strategies),
            "signals_total": sig_summary["total_signals"],
            "orders_total": sig_summary["total_orders"],
            "latest_signal_at": sig_summary["latest_signal_at"],
        }

    # --- Unified Auth, Doctor & Settings Routes ---

    @app.get("/api/auth/status")
    async def auth_status() -> dict[str, Any]:
        return auth_svc.get_status()

    @app.post("/api/auth/oauth/start")
    async def auth_oauth_start(req: OAuthStartRequest) -> dict[str, Any]:
        return await auth_svc.start_oauth_flow(
            region=req.region,
            client_name=req.client_name,
            force_reauth=req.force_reauth,
        )

    @app.post("/api/auth/oauth/cancel")
    async def auth_oauth_cancel() -> dict[str, Any]:
        return await auth_svc.cancel_oauth_flow()

    @app.post("/api/auth/token")
    async def auth_configure_token(req: TokenConfigRequest) -> dict[str, Any]:
        return auth_svc.configure_token_auth(
            app_key=req.app_key,
            app_secret=req.app_secret,
            access_token=req.access_token,
            region=req.region,
            enable_overnight=req.enable_overnight,
        )

    @app.post("/api/auth/prefs")
    async def auth_update_prefs(req: ConnectionPrefsRequest) -> dict[str, Any]:
        try:
            return auth_svc.update_connection_prefs(
                region=req.region,
                enable_overnight=req.enable_overnight,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/auth/doctor")
    async def auth_doctor() -> dict[str, Any]:
        return await auth_svc.run_doctor(allow_interactive_oauth=False)

    catalog_sync_lock = asyncio.Lock()

    @app.get("/api/cache")
    async def get_cache() -> dict[str, Any]:
        items = _build_cache_items()
        uni = _safe_load_universe(eff_universe_path)
        statics = {s.symbol.upper(): s for s in db.list_all_statics()}

        known_syms = set(statics.keys())
        for x in items:
            known_syms.add(x["symbol"].upper())
        for _, grp in uni.markets.items():
            for entry in grp.symbols:
                known_syms.add(entry.symbol.upper())
        for q_row in db.get_month_symbols():
            known_syms.add(q_row["symbol"].upper())
        catalog_names = db.lookup_catalog_names(list(known_syms))

        symbol_names: dict[str, str] = dict(catalog_names)
        for _, grp in uni.markets.items():
            for entry in grp.symbols:
                sym = entry.symbol.upper()
                if entry.name:
                    symbol_names[sym] = entry.name
        for sym, st in statics.items():
            if st.name_zh:
                symbol_names[sym] = st.name_zh
            elif sym not in symbol_names and st.name_en:
                symbol_names[sym] = st.name_en

        uni_symbols = [
            {
                "symbol": entry.symbol.upper(),
                "name": entry.name or symbol_names.get(entry.symbol.upper(), ""),
                "market": mkt.value,
                "session": (entry.session or grp.session).value,
            }
            for mkt, grp in uni.markets.items()
            for entry in grp.symbols
        ]
        disk_mb = round(data_store.disk_usage_bytes() / (1024 * 1024), 2)
        cat_stats = db.get_catalog_stats()
        cat_stats["syncing"] = catalog_sync_lock.locked()
        return {
            "disk_usage_mb": disk_mb,
            "total_series": len(items),
            "total_bars": sum(x["bar_count"] for x in items),
            "items": items,
            "universe_symbols": uni_symbols,
            "symbol_names": symbol_names,
            "catalog": cat_stats,
        }

    @app.get("/api/catalog/status")
    async def get_catalog_status() -> dict[str, Any]:
        stats = db.get_catalog_stats()
        stats["syncing"] = catalog_sync_lock.locked()
        return stats

    @app.post("/api/catalog/sync")
    async def post_catalog_sync(req: CatalogSyncRequest | None = None) -> dict[str, Any]:
        markets = tuple(req.markets) if req and req.markets else ("CN", "HK", "US")
        async with catalog_sync_lock:
            res = await data_sync_svc.sync_catalog(
                markets=markets,
                universe_path=eff_universe_path,
            )
        stats = db.get_catalog_stats()
        return {
            "total_upserted": res.total_upserted,
            "total_catalog_size": res.total_catalog_size,
            "by_market": res.by_market,
            "warnings": res.warnings,
            "updated_at": stats.get("updated_at"),
        }

    @app.get("/api/symbols/search")
    async def search_symbols(
        q: str = Query(default="", description="代码、中文简称、英文名或拼音首字母"),
        market: str | None = Query(default=None, description="可选市场过滤: CN | HK | US"),
        limit: int = Query(default=40, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        allow_online: bool = Query(default=True, description="本地目录未命中时自动走免费在线补全并写回缓存"),
    ) -> dict[str, Any]:
        query = q.strip()
        q_upper = query.upper()
        mkt_filter = market.upper() if market and market.upper() in ("CN", "HK", "US") else None

        cache_items = _build_cache_items()
        cached_map: dict[str, dict[str, Any]] = {}
        for c in cache_items:
            sym = c["symbol"].upper()
            prev = cached_map.get(sym)
            if prev is None or (c["period"] == "1m" and prev["period"] != "1m"):
                cached_map[sym] = c

        uni = _safe_load_universe(eff_universe_path)
        uni_map: dict[str, dict[str, Any]] = {}
        for mkt, grp in uni.markets.items():
            for entry in grp.symbols:
                uni_map[entry.symbol.upper()] = {
                    "symbol": entry.symbol.upper(),
                    "market": mkt.value,
                    "name": entry.name,
                }

        def _format_item(raw: dict[str, Any]) -> dict[str, Any]:
            sym = str(raw["symbol"]).upper()
            cov = cached_map.get(sym)
            uni_row = uni_map.get(sym)
            name_zh = str(raw.get("name_zh") or "")
            name_en = str(raw.get("name_en") or "")
            display_name = str(
                raw.get("name") or name_zh or (uni_row["name"] if uni_row else "") or name_en
            ).strip()
            return {
                "symbol": sym,
                "code": str(raw.get("code") or sym.split(".", 1)[0]),
                "market": str(raw.get("market") or "UNKNOWN"),
                "name": display_name,
                "name_zh": name_zh,
                "name_en": name_en,
                "asset_type": str(raw.get("asset_type") or "STOCK"),
                "cached": cov is not None,
                "in_universe": uni_row is not None,
                "cached_period": cov["period"] if cov else None,
                "cached_bars": int(cov["bar_count"]) if cov else 0,
            }

        # 1) Build filtered priority pool (cached first, then watchlist)
        matched_priority: list[dict[str, Any]] = []
        priority_syms: set[str] = set()

        def _consider_priority(raw: dict[str, Any]) -> None:
            sym = str(raw["symbol"]).upper()
            if sym in priority_syms:
                return
            if mkt_filter and str(raw.get("market", "")).upper() != mkt_filter:
                return
            if query:
                if not (
                    q_upper in sym
                    or q_upper in str(raw.get("code", "")).upper()
                    or query.lower() in str(raw.get("name", "")).lower()
                ):
                    return
            priority_syms.add(sym)
            matched_priority.append(_format_item(raw))

        for sym, cov in cached_map.items():
            _consider_priority(
                {
                    "symbol": sym,
                    "code": sym.split(".", 1)[0],
                    "market": cov["market"],
                    "name": cov["name"],
                    "name_zh": cov["name"],
                    "name_en": "",
                    "asset_type": "STOCK",
                }
            )
        for sym, u in uni_map.items():
            if sym not in cached_map:
                _consider_priority(
                    {
                        "symbol": sym,
                        "code": sym.split(".", 1)[0],
                        "market": u["market"],
                        "name": u["name"],
                        "name_zh": u["name"],
                        "name_en": "",
                        "asset_type": "STOCK",
                    }
                )

        # Slice priority pool for current page
        priority_count = len(matched_priority)
        page_items: list[dict[str, Any]] = []
        seen: set[str] = set()
        if offset < priority_count:
            for item in matched_priority[offset : offset + limit]:
                page_items.append(item)
                seen.add(item["symbol"])

        # 2) Continue seamlessly into local SQLite symbol_catalog (both search & full browse!)
        cat_stats = db.get_catalog_stats()
        catalog_total = int(cat_stats["total"])
        rem = limit - len(page_items)
        cat_offset = max(0, offset - priority_count)
        has_more = False

        if rem > 0 and catalog_total > 0:
            # Fetch `rem + 1` to determine `has_more` exactly without an extra COUNT(*) query
            cat_rows = db.search_symbol_catalog(
                query,
                market=mkt_filter,
                limit=rem + 1,
                offset=cat_offset,
                exclude_symbols=priority_syms,
            )
            if len(cat_rows) > rem:
                has_more = True
                cat_rows = cat_rows[:rem]
            for row in cat_rows:
                formatted = _format_item(row)
                if formatted["symbol"] not in seen:
                    seen.add(formatted["symbol"])
                    page_items.append(formatted)
        elif rem == 0:
            # Priority slice filled this page completely; check if more priority or catalog rows follow
            if offset + limit < priority_count:
                has_more = True
            elif catalog_total > 0:
                probe = db.search_symbol_catalog(
                    query,
                    market=mkt_filter,
                    limit=1,
                    offset=0,
                    exclude_symbols=priority_syms,
                )
                has_more = len(probe) > 0

        # 3) Best-effort free online suggest fallback (first page only, when local hits are sparse)
        used_online = False
        if offset == 0 and query and allow_online and (len(page_items) < min(5, limit) or catalog_total == 0):
            online_hits = await suggest_symbols_online(query, market=mkt_filter, limit=limit)
            if online_hits:
                used_online = True
                db.upsert_catalog_entries(online_hits)
                for row in online_hits:
                    if mkt_filter and str(row.get("market", "")).upper() != mkt_filter:
                        continue
                    formatted = _format_item(row)
                    if formatted["symbol"] not in seen:
                        seen.add(formatted["symbol"])
                        page_items.append(formatted)
                        if len(page_items) >= limit:
                            break
                catalog_total = int(db.get_catalog_stats()["total"])

        return {
            "query": query,
            "items": page_items[:limit],
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "next_offset": offset + len(page_items[:limit]),
            "catalog_total": catalog_total,
            "used_online_fallback": used_online,
        }

    @app.get("/api/sync/status")
    async def sync_status() -> dict[str, Any]:
        """Unified multi-source inbound sync & outbound cloud-backup status snapshot."""
        return {
            **data_sync_svc.get_status(),
            "backup": backup_svc.get_status(include_remote=False),
        }

    @app.post("/api/sync/tushare-config")
    async def update_tushare_config(req: TushareConfigUpdateRequest) -> dict[str, Any]:
        """Toggle Tushare data-source routing on/off (persisted to ~/.cairn/.env and hot-reloaded)."""
        auth_status = auth_svc.update_tushare_config(enabled=req.enabled)
        return {
            "tushare": data_sync_svc.get_status()["tushare"],
            "auth": auth_status,
        }

    @app.post("/api/sync")
    async def sync_data(req: SyncRequest) -> dict[str, Any]:
        """Unified cache-first incremental sync across Longbridge & Tushare (never disrupts monitor WS)."""
        target_list: list[tuple[str, TradeSessionFilter]] = []
        if req.symbols:
            for raw_sym in req.symbols:
                sym = raw_sym.strip().upper()
                if not sym:
                    continue
                try:
                    Market.from_symbol(sym)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                target_list.append((sym, req.session))
        else:
            uni = _safe_load_universe(eff_universe_path)
            for sym, _, sym_sess, _ in uni.all_symbols():
                target_list.append((sym, sym_sess))

        if not target_list:
            raise HTTPException(status_code=400, detail="没有指定同步标的，且 config/universe.yaml 为空")

        start_dt, end_dt = _parse_date_bounds(req.start, req.end, req.days, latest_cached_iso=None)
        reports: list[dict[str, Any]] = []
        try:
            if req.source != DataSource.TUSHARE:
                try:
                    syncer = await _get_syncer()
                    await syncer.sync_static_info([s for s, _ in target_list])
                except Exception:
                    pass
            for sym, sym_sess in target_list:
                rep = await _sync_symbol_now(
                    symbol=sym,
                    period=req.period,
                    session=sym_sess,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    force_refresh=req.force_refresh,
                    source=req.source,
                )
                reports.append(
                    {
                        "symbol": rep.symbol,
                        "source": rep.source,
                        "period": rep.period.value,
                        "session": rep.session.value,
                        "fetched_bars": rep.fetched_bars,
                        "total_cached_bars": rep.total_cached_bars,
                        "api_calls": rep.api_calls,
                        "cache_hit_only": rep.cache_hit_only,
                        "new_quota_consumed": rep.new_quota_consumed,
                        "history_floor_date": rep.history_floor_date,
                        "note": rep.note,
                    }
                )
        except CairnDomainError:
            raise
        except QuotaBudgetExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"同步失败：{exc}") from exc

        return {
            "source": req.source.value,
            "synced_count": len(reports),
            "total_fetched_bars": sum(r["fetched_bars"] for r in reports),
            "total_api_calls": sum(r["api_calls"] for r in reports),
            "reports": reports,
        }

    @app.get("/api/quota")
    async def get_quota(month: str | None = Query(default=None)) -> dict[str, Any]:
        m = month or db.current_month_key()
        rows = db.get_month_symbols(m)
        return {
            "month": m,
            "used": len(rows),
            "budget": auth_svc.settings.cairn_monthly_quota_budget,
            "official_cap": 400,
            "symbols": rows,
        }

    @app.post("/api/quota/seed")
    async def seed_quota(req: QuotaSeedRequest) -> dict[str, Any]:
        syms = [s.strip().upper() for s in req.symbols if s.strip()]
        added = db.seed_month_symbols(syms)
        rows = db.get_month_symbols()
        return {
            "added": added,
            "month": db.current_month_key(),
            "used": len(rows),
            "budget": auth_svc.settings.cairn_monthly_quota_budget,
        }

    @app.get("/api/bars")
    async def get_bars(
        symbol: str = Query(..., min_length=3),
        period: Period = Query(default=Period.MIN_1),
        session: TradeSessionFilter = Query(default=TradeSessionFilter.INTRADAY),
        adjust: AdjustMode = Query(default=AdjustMode.FORWARD),
        start: str | None = Query(default=None),
        end: str | None = Query(default=None),
        days: int | None = Query(default=None, ge=1, le=3650),
        limit: int = Query(default=10000, ge=10, le=50000),
        indicators: str | None = Query(default=None),
        auto_sync: bool = Query(default=False),
        refresh_latest: bool = Query(default=False),
    ) -> dict[str, Any]:
        sym = symbol.upper().strip()
        try:
            market = Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        sync_info: dict[str, Any] | None = None
        if auto_sync or refresh_latest:
            bars, sync_info = await _load_or_auto_sync_bars(
                symbol=sym,
                period=period,
                session=session,
                adjust=adjust,
                start=start,
                end=end,
                days=days,
                auto_sync=auto_sync,
                refresh_latest=refresh_latest,
            )
        else:
            cov = db.get_sync_coverage(sym, period.value, session.value)
            start_dt, end_dt = _parse_date_bounds(
                start, end, days, latest_cached_iso=cov["latest_ts"] if cov else None
            )
            bars = await asyncio.to_thread(
                data_store.load_bars,
                sym,
                period,
                start_dt,
                end_dt,
                session,
                adjust,
            )

        truncated = False
        if len(bars) > limit:
            bars = bars[-limit:]
            truncated = True

        requested_indicators = [x.strip() for x in (indicators or "").split(",") if x.strip()]
        computed_indicators = (
            await asyncio.to_thread(compute_common_indicators, bars, requested_indicators)
            if requested_indicators and bars
            else {}
        )
        payload: dict[str, Any] = {
            "symbol": sym,
            "market": market.value,
            "timezone": str(MARKET_TIMEZONES[market]),
            "period": period.value,
            "session": session.value,
            "adjust": adjust.value,
            "count": len(bars),
            "truncated": truncated,
            "bars": [_serialize_bar(b) for b in bars],
            "indicators": computed_indicators,
        }
        if sync_info is not None:
            payload["sync_info"] = sync_info
        return payload

    @app.get("/api/strategies")
    async def get_strategies() -> dict[str, Any]:
        strat_cfg = _safe_load_strategies(eff_strategies_path)
        return {
            "builtins": list_strategy_metadata(),
            "objectives": sorted(SUPPORTED_OBJECTIVES),
            "ai_status": ai_svc.get_status(),
            "configured": [
                {
                    "name": s.name,
                    "type": s.type,
                    "enabled": s.enabled,
                    "period": s.period.value,
                    "symbols": s.symbols,
                    "params": s.params,
                }
                for s in strat_cfg.strategies
            ],
        }

    # --- Global Markets Dashboard (Zero Longbridge Quota, Split Parallel APIs + Disk SWR + Multi-Period K-line) ---

    async def _safe_market_temperatures(
        *,
        as_of: str | None = None,
        force_refresh: bool = False,
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        if not auth_svc.get_status().get("ready"):
            return {}
        try:
            return await asyncio.wait_for(
                news_svc.get_market_temperatures(
                    as_of=as_of,
                    force_refresh=force_refresh,
                ),
                timeout=timeout_seconds,
            )
        except Exception:
            return {}

    @app.get("/api/markets/global/quotes")
    async def get_global_market_quotes(
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await global_mkt_svc.get_quotes_snapshot(force_refresh=force_refresh)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取全球市场实时报价失败：{exc}") from exc

    @app.get("/api/markets/global/timeline")
    async def get_global_market_timeline(
        as_of: str | None = Query(default=None, description="可选历史日期 YYYY-MM-DD，用于时间轴回溯"),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await global_mkt_svc.get_timeline_snapshot(
                as_of=as_of,
                force_refresh=force_refresh,
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取全球市场历史时间轴失败：{exc}") from exc

    @app.get("/api/markets/global/macro")
    async def get_global_market_macro(
        as_of: str | None = Query(default=None, description="可选历史日期 YYYY-MM-DD，用于时间轴回溯"),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            temps, macro_payload = await asyncio.gather(
                _safe_market_temperatures(as_of=as_of, force_refresh=force_refresh),
                global_mkt_svc.get_macro_snapshot(
                    as_of=as_of,
                    force_refresh=force_refresh,
                ),
            )
            macro_payload["market_temperatures"] = temps
            return macro_payload
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取全球宏观与情绪指标失败：{exc}") from exc

    @app.get("/api/markets/global")
    async def get_global_markets(
        as_of: str | None = Query(default=None, description="可选历史日期 YYYY-MM-DD，用于时间轴回溯"),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            temps, snap = await asyncio.gather(
                _safe_market_temperatures(as_of=as_of, force_refresh=force_refresh),
                global_mkt_svc.get_snapshot(
                    as_of=as_of,
                    force_refresh=force_refresh,
                ),
            )
            snap["market_temperatures"] = temps
            return snap
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取全球市场行情失败：{exc}") from exc

    @app.get("/api/markets/global/kline")
    async def get_global_market_kline(
        asset_id: str = Query(..., min_length=1),
        period: str = Query(default="day", description="day | 1h | 5m | 1m"),
        as_of: str | None = Query(default=None),
        intraday_only: bool = Query(default=False),
        indicators: str | None = Query(default=None),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        req_inds = [x.strip() for x in (indicators or "").split(",") if x.strip()]
        try:
            return await global_mkt_svc.get_asset_kline(
                asset_id,
                period=period,
                as_of=as_of,
                intraday_only=intraday_only,
                indicators=req_inds,
                force_refresh=force_refresh,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取全球标的 K 线失败：{exc}") from exc

    @app.get("/api/markets/global/macro-history")
    async def get_global_macro_history(
        indicator_id: str = Query(..., min_length=1, description="TEMP_HK | TEMP_US | TEMP_CN | CNN_FNG | CRYPTO_FNG | GOLD_SILVER_RATIO | US_CN_SPREAD"),
        as_of: str | None = Query(default=None),
        days: int = Query(default=1095, ge=30, le=1200),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await global_mkt_svc.get_macro_indicator_history(
                indicator_id,
                as_of=as_of,
                days=days,
                force_refresh=force_refresh,
                news_service=news_svc,
            )
        except CairnDomainError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取宏观情绪历史走势失败：{exc}") from exc

    @app.get("/api/markets/global/favorites")
    async def get_global_market_favorites() -> dict[str, Any]:
        return {
            "scope": "global_markets",
            "items": db.list_favorites("global_markets"),
        }

    @app.put("/api/markets/global/favorites")
    async def update_global_market_favorites(req: GlobalFavoritesUpdateRequest) -> dict[str, Any]:
        saved = db.set_favorites(req.items, scope="global_markets")
        return {
            "scope": "global_markets",
            "items": saved,
        }

    @app.get("/api/ops/errors")
    async def get_ops_errors(
        source: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        return {
            "summary": ops_db.get_summary(),
            "items": ops_db.list_api_errors(source=source, limit=limit),
        }

    def _parse_hhmm_web(raw: str) -> tuple[int, int]:
        parts = raw.strip().split(":")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise HTTPException(status_code=400, detail=f"时间格式必须为 HH:MM，收到: {raw}")
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise HTTPException(status_code=400, detail=f"时间超出范围: {raw}")
        return h, m

    @app.get("/api/ops/report")
    async def get_ops_report(
        hours: int = Query(default=24, ge=1, le=720),
    ) -> dict[str, Any]:
        report = ops_db.get_ops_report(hours=hours)
        ld_status = await asyncio.to_thread(daemon_mgr.get_launchd_status)
        schedules = await asyncio.to_thread(ops_svc.get_schedules_status)
        backup_st = await asyncio.to_thread(backup_svc.get_status, include_remote=False)
        sync_corpus = await asyncio.to_thread(
            data_sync_svc.get_background_sync_corpus_summary,
            universe_path=eff_universe_path,
        )
        active_tasks = {
            name: (not task.done())
            for name, task in list(ops_bg_tasks.items())
        }
        return {
            **report,
            "daemon": {
                "running": daemon_mgr.status(clean_stale=False).running or bool(ld_status.get("loaded")),
                "launchd": ld_status,
                "web": read_web_runtime(cfg.cairn_data_dir, clean_stale=False, probe_default_port=False),
            },
            "schedules": schedules,
            "backup": backup_st,
            "sync_corpus": sync_corpus,
            "active_tasks": active_tasks,
        }

    def _resolve_symbol_names(symbols: list[str]) -> dict[str, str]:
        normalized = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
        if not normalized:
            return {}
        uni = _safe_load_universe(eff_universe_path)
        uni_names: dict[str, str] = {}
        for _, grp in uni.markets.items():
            for entry in grp.symbols:
                if entry.name:
                    uni_names[entry.symbol.upper()] = entry.name
        statics = {s.symbol.upper(): s for s in db.list_all_statics()}
        catalog_names = db.lookup_catalog_names(normalized)
        out: dict[str, str] = {}
        for sym in normalized:
            st = statics.get(sym)
            name = (
                (st.name_zh or uni_names.get(sym, "") or catalog_names.get(sym, "") or st.name_en)
                if st
                else (uni_names.get(sym, "") or catalog_names.get(sym, ""))
            )
            if name:
                out[sym] = name
        return out

    @app.get("/api/ops/gaps")
    async def get_ops_gaps(
        lookback_days: int = Query(default=14, ge=1, le=90),
        market: str | None = Query(default=None),
        include_verified: bool = Query(default=False),
    ) -> dict[str, Any]:
        mkt_set: set[Market] | None = None
        if market and market.strip():
            try:
                mkt_set = {Market(market.strip().upper())}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效市场 '{market}'") from exc
        audit = await asyncio.to_thread(
            data_sync_svc.audit_gaps,
            markets=mkt_set,
            lookback_days=lookback_days,
            include_verified=include_verified,
        )
        sliced_gaps = audit["gaps"][:200]
        name_map = _resolve_symbol_names([g.symbol for g in sliced_gaps])
        return {
            **{k: v for k, v in audit.items() if k != "gaps"},
            "gaps": [
                {**g.to_dict(), "name": name_map.get(g.symbol.upper(), "")}
                for g in sliced_gaps
            ],
        }

    @app.get("/api/ops/audit")
    async def get_ops_audit(
        market: str | None = Query(default=None, description="可选市场过滤: CN | HK | US"),
        period: str | None = Query(default=None, description="可选周期过滤: day | 1m | 1h"),
        symbols: str | None = Query(default=None, description="可选逗号分隔标的列表"),
        cliff_drop_pct: float = Query(default=0.35, ge=0.05, le=0.95),
        stale_days: int = Query(default=14, ge=0, le=3650),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        eff_market: Market | None = None
        if market and market.strip():
            try:
                eff_market = Market(market.strip().upper())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效市场 '{market}'") from exc

        eff_period: Period | None = None
        if period and period.strip() and period.strip().lower() != "all":
            try:
                eff_period = Period(period.strip().lower())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效周期 '{period}'") from exc

        sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
        report = await asyncio.to_thread(
            audit_market_data_store,
            data_store,
            db,
            market=eff_market,
            period=eff_period,
            symbols=sym_list,
            cliff_drop_pct=cliff_drop_pct,
            stale_days=stale_days,
        )
        payload = report.to_dict()
        payload["total_issues"] = len(report.issues)
        payload["issues"] = payload["issues"][:limit]
        return payload

    @app.post("/api/ops/repair-gaps")
    async def post_ops_repair_gaps(req: OpsRepairGapsRequest | None = None) -> dict[str, Any]:
        eff = req or OpsRepairGapsRequest()
        mkt_set: set[Market] | None = None
        if eff.market and eff.market.strip():
            try:
                mkt_set = {Market(eff.market.strip().upper())}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效市场 '{eff.market}'") from exc

        existing = ops_bg_tasks.get("repair_gaps")
        if existing is not None and not existing.done():
            return {
                "started": False,
                "already_running": True,
                "message": "已有 1m 缺口补全任务正在后台运行，请稍后刷新查看进度。",
            }

        async def _runner() -> dict[str, Any]:
            return await ops_svc.run_gap_repair(
                markets=mkt_set,
                lookback_days=eff.lookback_days,
                max_retries=eff.max_retries,
                trigger_source="web",
                alert_on_failure=True,
                universe_path=eff_universe_path,
            )

        if not eff.background:
            return await _runner()

        ops_bg_tasks["repair_gaps"] = asyncio.create_task(_runner(), name="cairn-web-ops-repair-gaps")
        return {
            "started": True,
            "already_running": False,
            "message": f"已启动后台 1m 缺口精确补全（近 {eff.lookback_days} 天，最多重试 {eff.max_retries} 次）",
        }

    @app.post("/api/ops/sync-daily")
    async def post_ops_sync_daily(req: OpsSyncDailyRequest | None = None) -> dict[str, Any]:
        eff = req or OpsSyncDailyRequest()
        mkt_set: set[Market] | None = None
        if eff.markets:
            try:
                mkt_set = {Market(m.strip().upper()) for m in eff.markets if m.strip()}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效市场列表: {eff.markets}") from exc

        existing = ops_bg_tasks.get("sync_daily")
        if existing is not None and not existing.done():
            return {
                "started": False,
                "already_running": True,
                "message": "已有每日增量同步任务正在后台运行，请稍后刷新。",
            }

        async def _runner() -> dict[str, Any]:
            return await ops_svc.run_daily_sync(
                markets=mkt_set,
                source=DataSource.LONGBRIDGE,
                max_retries=eff.max_retries,
                trigger_source="web",
                alert_on_failure=True,
                universe_path=eff_universe_path,
            )

        if not eff.background:
            return await _runner()

        mkt_label = ",".join(sorted(m.value for m in mkt_set)) if mkt_set else "全三地"
        ops_bg_tasks["sync_daily"] = asyncio.create_task(_runner(), name="cairn-web-ops-sync-daily")
        return {
            "started": True,
            "already_running": False,
            "message": f"已启动后台 Longbridge 增量同步（{mkt_label}，最多重试 {eff.max_retries} 次）",
        }

    @app.get("/api/ops/freshness")
    async def get_ops_freshness() -> dict[str, Any]:
        return await asyncio.to_thread(data_sync_svc.get_freshness_report)

    @app.post("/api/ops/sync-macro")
    async def post_ops_sync_macro(
        scopes: str = Query(default="cn,us"),
        lookback_days: int = Query(default=20, ge=5, le=180),
        background: bool = Query(default=True),
    ) -> dict[str, Any]:
        scope_set = {x.strip().lower() for x in scopes.split(",") if x.strip()} or {"cn", "us"}
        existing = ops_bg_tasks.get("sync_macro")
        if existing is not None and not existing.done():
            return {
                "started": False,
                "already_running": True,
                "message": "已有宏观/ETF 增量同步任务正在后台运行，请稍后刷新。",
            }

        async def _runner() -> dict[str, Any]:
            return await ops_svc.run_macro_sync(
                scopes=scope_set,
                lookback_days=lookback_days,
                trigger_source="web",
                alert_on_failure=True,
            )

        if not background:
            return await _runner()

        ops_bg_tasks["sync_macro"] = asyncio.create_task(_runner(), name="cairn-web-ops-sync-macro")
        return {
            "started": True,
            "already_running": False,
            "message": f"已启动后台宏观/ETF/因子增量同步（{','.join(sorted(scope_set))}，近 {lookback_days} 天）",
        }

    @app.post("/api/ops/alert-test")
    async def post_ops_alert_test() -> dict[str, Any]:
        outcomes = await ops_svc.send_ops_alert(
            title="Cairn Web 运维告警通道测试",
            job_name="ops_alert_web_test",
            summary="来自 Web 运维中心的测试告警卡片（验证飞书 Card 2.0 与 macOS 系统通知）。",
            failed_items=[
                {"target": "700.HK (1m)", "attempts": 16, "error": "模拟测试：重试 15 次后告警联调"}
            ],
            total_items=1,
            failed_count=1,
            max_retries=15,
            retries_total=15,
            duration_seconds=0.1,
            trigger_source="web",
            severity="warning",
        )
        return {"ok": any(outcomes.values()), "outcomes": outcomes}

    @app.post("/api/ops/schedule")
    async def post_ops_schedule(req: OpsScheduleRequest) -> dict[str, Any]:
        try:
            if req.enabled:
                apac_hm = _parse_hhmm_web(req.apac)
                us_hm = _parse_hhmm_web(req.us)
                gap_hm = _parse_hhmm_web(req.gap_check)
                installed = await asyncio.to_thread(
                    ops_svc.install_schedules,
                    apac_hm=apac_hm,
                    us_hm=us_hm,
                    gap_check_hm=gap_hm,
                    max_retries=req.max_retries,
                )
                return {
                    "ok": True,
                    "enabled": True,
                    "schedules": await asyncio.to_thread(ops_svc.get_schedules_status),
                    "installed_count": len(installed),
                }
            removed = await asyncio.to_thread(ops_svc.uninstall_schedules)
            return {
                "ok": True,
                "enabled": False,
                "schedules": await asyncio.to_thread(ops_svc.get_schedules_status),
                "removed": removed,
            }
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Longbridge News / Market Temperature & Pluggable AI Routes ---

    @app.get("/api/news")
    async def get_news(
        symbol: str = Query(..., min_length=3),
        limit: int = Query(default=30, ge=1, le=60),
        include_topics: bool = Query(default=True),
        include_temps: bool = Query(default=True),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        sym = symbol.upper().strip()
        try:
            Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            return await news_svc.get_symbol_intel(
                sym,
                limit=limit,
                include_topics=include_topics,
                include_temps=include_temps,
                force_refresh=force_refresh,
            )
        except CairnDomainError:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拉取长桥资讯失败：{exc}") from exc

    @app.get("/api/ai/status")
    async def get_ai_status() -> dict[str, Any]:
        return ai_svc.get_status()

    @app.post("/api/ai/config")
    async def update_ai_config(req: AiConfigUpdateRequest) -> dict[str, Any]:
        try:
            return ai_svc.update_config(
                provider=req.provider,
                model=req.model,
                thinking_level=req.thinking_level,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/ai/analyze")
    async def analyze_with_ai(req: AiAnalyzeRequest) -> dict[str, Any]:
        sym = req.symbol.upper().strip()
        try:
            market = Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not ai_svc.get_status()["configured"]:
            raise HTTPException(
                status_code=400,
                detail=ai_svc.provider.missing_config_hint(),
            )

        # Load recent bars (cache-first, optional auto-sync; non-fatal if unavailable so news-only still works)
        bars: list[Bar] = []
        sync_info: dict[str, Any] | None = None
        try:
            bars, sync_info = await _load_or_auto_sync_bars(
                symbol=sym,
                period=req.period,
                session=req.session,
                adjust=req.adjust,
                start=None,
                end=None,
                days=req.days,
                auto_sync=req.auto_sync,
            )
        except HTTPException:
            bars = []
        except CairnDomainError:
            bars = []

        # Fetch Longbridge news, topics, and market temperature (best-effort so offline bars still analyze)
        intel: dict[str, Any] = {"news": [], "topics": [], "market_temperatures": {}}
        try:
            intel = await news_svc.get_symbol_intel(
                sym,
                limit=20,
                include_topics=True,
                include_temps=True,
                force_refresh=req.force_refresh_news,
            )
        except Exception:
            pass

        if not bars and not intel.get("news"):
            raise HTTPException(
                status_code=404,
                detail=f"既无 {sym} 的本地 K 线缓存也未能获取到长桥资讯，请先完成 Longbridge 授权或同步数据。",
            )

        st = db.get_static(sym)
        lot_size = st.lot_size if st else None

        macro_ctx: dict[str, Any] | None = None
        try:
            macro_ctx = await jin10_svc.build_ai_macro_context(symbol=sym, market=market)
        except Exception:
            macro_ctx = None

        try:
            report = await ai_svc.analyze_symbol_intel(
                symbol=sym,
                period=req.period.value,
                bars=bars,
                news=intel.get("news", []),
                topics=intel.get("topics", []),
                market_temperatures=intel.get("market_temperatures", {}),
                macro_context=macro_ctx,
                model=req.model,
                thinking_level=req.thinking_level,
                lot_size=lot_size,
                run_backtest=req.run_backtest,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"AI 研判调用失败：{exc}") from exc

        analysis_id = uuid.uuid4().hex[:16]
        report["analysis_id"] = analysis_id
        vp_snap = report.get("volume_price_snapshot") or {}
        key_levels = report.get("key_levels") or {}
        bt_ver = report.get("backtest_verification") or {}
        bt_strats = bt_ver.get("strategies") or []
        best_bt_ret = bt_strats[0].get("total_return_pct") if bt_strats else None

        try:
            db.log_ai_analysis(
                {
                    "analysis_id": analysis_id,
                    "symbol": sym,
                    "market": market.value,
                    "period": req.period.value,
                    "session": req.session.value,
                    "provider": report.get("provider", ""),
                    "model": report.get("model", ""),
                    "thinking_level": report.get("thinking_level", ""),
                    "verdict": report.get("verdict", "NEUTRAL"),
                    "verdict_label": report.get("verdict_label", ""),
                    "confidence": report.get("confidence", 0.5),
                    "sentiment_score": report.get("sentiment_score", 0.0),
                    "headline": report.get("headline", ""),
                    "base_price": vp_snap.get("latest_close"),
                    "base_bar_ts": vp_snap.get("latest_timestamp"),
                    "support_level": key_levels.get("support"),
                    "resistance_level": key_levels.get("resistance"),
                    "recommended_strategy": (report.get("recommended_strategy") or {}).get("type", ""),
                    "backtest_top_strategy": bt_ver.get("best_strategy") or "",
                    "backtest_best_return_pct": best_bt_ret,
                    "payload": {
                        "volume_price_diagnosis": report.get("volume_price_diagnosis", ""),
                        "recommended_strategy": report.get("recommended_strategy"),
                        "risks": report.get("risks", []),
                    },
                    "created_at": report.get("generated_at"),
                }
            )
        except Exception:
            pass

        if sync_info is not None:
            report["sync_info"] = sync_info
        return report

    @app.get("/api/ai/history")
    async def get_ai_history(
        symbol: str | None = None,
        period: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        sym = symbol.upper().strip() if symbol and symbol.strip() else None
        rows = db.list_ai_analyses(symbol=sym, period=period, limit=limit)
        return await asyncio.to_thread(evaluate_ai_analyses_history, rows, data_store)

    @app.get("/api/macro/csi300-etf-ratio")
    async def get_csi300_etf_ratio(
        start: str | None = None,
        end: str | None = None,
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        refresh_result: dict[str, Any] | None = None
        if refresh:
            refresh_result = await data_sync_svc.refresh_macro_datasets(
                scopes={"csi300"},
                lookback_days=20,
                include_daily_basic=False,
                include_free=True,
                sync_csi300_bars=True,
            )
        report = await asyncio.to_thread(
            macro_store.build_csi300_etf_ratio_report,
            start_date=start,
            end_date=end,
        )
        if refresh_result is not None:
            report["refresh_result"] = {
                "updated_tables": refresh_result.get("updated_tables", 0),
                "rows_upserted": refresh_result.get("rows_upserted", 0),
                "bars_synced": refresh_result.get("bars_synced") or {},
                "errors": refresh_result.get("errors") or {},
            }
        return report

    # --- Jin10 Financial Data MCP Routes (7x24 Flash / Deep News / Calendar / Macro Quotes) ---

    def _raise_jin10_http_error(exc: Exception) -> None:
        if isinstance(exc, Jin10NotConfiguredError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(exc, Jin10QuotaExceededError):
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(exc, Jin10McpError):
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=f"金十数据 MCP 请求失败：{exc}") from exc

    @app.get("/api/jin10/status")
    async def get_jin10_status() -> dict[str, Any]:
        return jin10_svc.get_status()

    @app.post("/api/jin10/config")
    async def update_jin10_config(req: Jin10ConfigUpdateRequest) -> dict[str, Any]:
        try:
            return jin10_svc.update_config(
                enabled=req.enabled,
                token=req.token,
                server_url=req.server_url,
                daily_budget=req.daily_budget,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jin10/test")
    async def test_jin10_connection() -> dict[str, Any]:
        try:
            return await jin10_svc.test_connection()
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/codes")
    async def get_jin10_codes(force_refresh: bool = Query(default=False)) -> dict[str, Any]:
        try:
            return await jin10_svc.get_codes(force_refresh=force_refresh)
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/quote")
    async def get_jin10_quote(
        code: str = Query(..., min_length=1, max_length=32),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await jin10_svc.get_quote(code, force_refresh=force_refresh)
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/quotes")
    async def get_jin10_quotes_batch(
        codes: str | None = Query(default=None, description="逗号分隔品种代码，留空返回默认宏观核心8品种"),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        if not jin10_svc.is_ready():
            raise HTTPException(status_code=400, detail="金十数据 MCP 未启用或未配置 Token")
        code_list = (
            [c.strip().upper() for c in codes.split(",") if c.strip()][:16]
            if codes and codes.strip()
            else list(DEFAULT_MACRO_QUOTE_CODES)
        )
        items = await jin10_svc.get_quotes_batch(code_list, force_refresh=force_refresh)
        return {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "count": len(items),
            "items": items,
        }

    @app.get("/api/jin10/kline")
    async def get_jin10_kline(
        code: str = Query(..., min_length=1, max_length=32),
        time_ts: int | None = Query(default=None, alias="time", ge=0),
        count: int = Query(default=100, ge=1, le=100),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await jin10_svc.get_kline(
                code,
                start_time=time_ts,
                count=count,
                force_refresh=force_refresh,
            )
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/flash")
    async def get_jin10_flash(
        cursor: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=64),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            if keyword and keyword.strip():
                res = await jin10_svc.search_flash(keyword.strip(), force_refresh=force_refresh)
                return {**res, "mode": "search"}
            res = await jin10_svc.list_flash(cursor=cursor, force_refresh=force_refresh)
            return {**res, "mode": "list"}
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/news")
    async def get_jin10_news(
        cursor: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=64),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            if keyword and keyword.strip():
                res = await jin10_svc.search_news(
                    keyword.strip(),
                    cursor=cursor,
                    force_refresh=force_refresh,
                )
                return {**res, "mode": "search"}
            res = await jin10_svc.list_news(cursor=cursor, force_refresh=force_refresh)
            return {**res, "mode": "list"}
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/news/{news_id}")
    async def get_jin10_news_detail(
        news_id: str,
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await jin10_svc.get_news(news_id, force_refresh=force_refresh)
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.get("/api/jin10/calendar")
    async def get_jin10_calendar(
        min_star: int = Query(default=1, ge=1, le=5),
        date: str | None = Query(default=None, max_length=16),
        keyword: str | None = Query(default=None, max_length=64),
        upcoming_only: bool = Query(default=False),
        force_refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await jin10_svc.get_calendar(
                min_star=min_star,
                date_filter=date,
                keyword=keyword,
                upcoming_only=upcoming_only,
                force_refresh=force_refresh,
            )
        except Exception as exc:
            _raise_jin10_http_error(exc)

    @app.post("/api/macro/gold/refresh")
    async def refresh_gold_macro_archive(
        include_historical_fomc: bool = Query(default=True),
        score_fomc: bool = Query(default=True),
    ) -> dict[str, Any]:
        return await gold_radar_svc.refresh_gold_archive(
            include_historical_fomc=include_historical_fomc,
            score_fomc=score_fomc,
        )

    @app.get("/api/macro/gold/radar")
    async def get_gold_macro_radar(
        symbol: str = Query(default="GLD.US", min_length=3, max_length=24),
        archive_decision: bool = Query(default=True),
        force_refresh_jin10: bool = Query(default=False),
    ) -> dict[str, Any]:
        return await gold_radar_svc.scan_live_radar(
            symbol=symbol,
            archive_jin10_decision=archive_decision,
            force_refresh_jin10=force_refresh_jin10,
        )

    _MACRO_STRATEGY_KEYS = {
        "etf_flow_regime",
        "macro_all_weather",
        "us_macro_all_weather",
        "gold_macro_all_weather",
    }

    def _build_macro_initial_state(strategy_key: str) -> dict[str, Any] | None:
        if strategy_key == "etf_flow_regime":
            ratio_map = macro_store.get_csi300_ratio_series_map()
            if not ratio_map:
                return None
            return {"macro_csi300_ratio": ratio_map}
        if strategy_key == "macro_all_weather":
            bundle = macro_store.get_macro_all_weather_bundle()
            if not (
                bundle.get("erp_by_date")
                or bundle.get("m1_accel_by_date")
                or bundle.get("credit_impulse_by_date")
            ):
                return None
            return {"macro_all_weather": bundle}
        if strategy_key == "us_macro_all_weather":
            bundle = macro_store.get_us_macro_bundle()
            if not (
                bundle.get("dy2_60d_by_date")
                or bundle.get("dreal10_60d_by_date")
                or bundle.get("tbr_slope_by_date")
            ):
                return None
            return {"us_macro_all_weather": bundle}
        if strategy_key == "gold_macro_all_weather":
            bundle = macro_store.get_gold_macro_bundle()
            if not (
                bundle.get("dy2_60d_by_date")
                or bundle.get("tbr_slope_by_date")
                or bundle.get("y2_minus_dff_by_date")
                or bundle.get("dslope_10_2_60d_by_date")
            ):
                return None
            return {"gold_macro_all_weather": bundle}
        return None

    @app.post("/api/backtest/run")
    async def run_backtest(req: BacktestRunRequest) -> dict[str, Any]:
        sym = req.symbol.upper()
        try:
            Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        strat_key = req.strategy_type.lower().strip()
        if strat_key not in STRATEGY_REGISTRY:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown strategy_type '{req.strategy_type}'. Available: {sorted(STRATEGY_REGISTRY)}",
            )

        strat_cls = STRATEGY_REGISTRY[strat_key]
        merged_params = {**strat_cls.default_params(), **req.params}
        if not _safe_validate_params(strat_cls, merged_params):
            raise HTTPException(status_code=400, detail=f"策略参数不合法: {merged_params}")

        initial_state: dict[str, Any] | None = None
        ai_meta: dict[str, Any] | None = None
        if strat_key in _MACRO_STRATEGY_KEYS:
            initial_state = await asyncio.to_thread(_build_macro_initial_state, strat_key)
            if initial_state is None:
                raise HTTPException(
                    status_code=400,
                    detail="本地尚未同步对应的宏观归档数据（300ETF占比 / M1 / 社融 / 国债利率），请先执行 Tushare 宏观归档同步。",
                )
        elif strat_key == "cross_asset_rotation":
            prem_map = await asyncio.to_thread(macro_store.get_etf_premium_map, [sym])
            if prem_map:
                initial_state = {"etf_premium_by_symbol": prem_map}
        elif strat_key == "ai_fusion":
            ai_status = ai_svc.get_status()
            if not ai_status["configured"]:
                raise HTTPException(
                    status_code=400,
                    detail=ai_svc.provider.missing_config_hint(),
                )
            eff_model = (req.ai_model or "").strip() or ai_status["model"]
            eff_thinking = (req.ai_thinking_level or "").strip() or ai_status.get("thinking_level", "medium")
            news_items: list[dict[str, Any]] = []
            try:
                news_items = await news_svc.get_news(sym, limit=30)
            except Exception:
                news_items = []

            class _ModelBoundEvaluator:
                def evaluate_bar(self, **kwargs: Any):
                    return ai_svc.evaluate_bar(
                        model=eff_model,
                        thinking_level=eff_thinking,
                        **kwargs,
                    )

            ai_stats: dict[str, Any] = {
                "calls": 0,
                "cache_hits": 0,
                "buy_votes": 0,
                "sell_votes": 0,
                "hold_votes": 0,
                "errors": 0,
                "provider": ai_status["provider"],
                "provider_label": ai_status["provider_label"],
                "model": eff_model,
                "thinking_level": eff_thinking,
                "news_loaded": len(news_items),
            }
            initial_state = {
                "ai_evaluator": _ModelBoundEvaluator(),
                "news_items": news_items,
                "ai_stats": ai_stats,
            }
            ai_meta = ai_stats

        bars, sync_info = await _load_or_auto_sync_bars(
            symbol=sym,
            period=req.period,
            session=req.session,
            adjust=req.adjust,
            start=req.start,
            end=req.end,
            days=req.days,
            auto_sync=req.auto_sync,
            refresh_latest=req.refresh_latest,
        )

        def _exec() -> dict[str, Any]:
            st = db.get_static(sym)
            strategy = create_strategy(req.strategy_type, name=req.strategy_type, params=merged_params)
            engine = BacktestEngine(
                initial_capital=req.capital,
                position_pct=req.position_pct,
                slippage_bps=req.slippage_bps,
                lot_size=st.lot_size if st else None,
                cash_yield_annual=req.cash_yield_annual,
            )
            res = engine.run(
                sym,
                req.period,
                bars,
                strategy,
                record_indicators=req.include_indicators,
                initial_state=dict(initial_state) if initial_state else None,
            )
            payload = _serialize_backtest_result(
                res,
                bars=bars if req.include_bars else None,
                params=merged_params,
                include_series=True,
            )
            if sync_info is not None:
                payload["sync_info"] = sync_info
            if ai_meta is not None:
                payload["ai_stats"] = ai_meta
            return payload

        return await asyncio.to_thread(_exec)

    @app.post("/api/backtest/batch")
    async def run_backtest_batch(req: BacktestBatchRequest) -> dict[str, Any]:
        strat_key = req.strategy_type.lower().strip()
        if strat_key not in STRATEGY_REGISTRY:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown strategy_type '{req.strategy_type}'",
            )

        strat_cls = STRATEGY_REGISTRY[strat_key]
        if not strat_cls.SUPPORTS_GRID:
            raise HTTPException(
                status_code=400,
                detail=f"策略 '{strat_cls.DISPLAY_NAME or strat_key}' 不支持多标的批量扫描，请运行单标的回测。",
            )
        merged_params = {**strat_cls.default_params(), **req.params}
        if not _safe_validate_params(strat_cls, merged_params):
            raise HTTPException(status_code=400, detail=f"策略参数不合法: {merged_params}")

        batch_initial_state: dict[str, Any] | None = None
        if strat_key in _MACRO_STRATEGY_KEYS:
            batch_initial_state = await asyncio.to_thread(_build_macro_initial_state, strat_key)
            if batch_initial_state is None:
                raise HTTPException(
                    status_code=400,
                    detail="本地尚未同步对应的宏观归档数据，无法运行宏观策略。",
                )

        summaries: list[dict[str, Any]] = []
        missing: list[str] = []
        synced_symbols: list[str] = []
        first_domain_err: CairnDomainError | None = None

        seen_syms: set[str] = set()
        for raw_sym in req.symbols:
            sym = raw_sym.strip().upper()
            if not sym or sym in seen_syms:
                continue
            seen_syms.add(sym)
            try:
                Market.from_symbol(sym)
            except ValueError:
                missing.append(sym)
                continue
            try:
                bars, sync_info = await _load_or_auto_sync_bars(
                    symbol=sym,
                    period=req.period,
                    session=req.session,
                    adjust=req.adjust,
                    start=req.start,
                    end=req.end,
                    days=req.days,
                    auto_sync=req.auto_sync,
                )
                if sync_info is not None:
                    synced_symbols.append(sym)
            except CairnDomainError as exc:
                if first_domain_err is None:
                    first_domain_err = exc
                missing.append(sym)
                continue
            except HTTPException:
                missing.append(sym)
                continue

            def _run_one(target_sym: str = sym, target_bars: list[Bar] = bars) -> dict[str, Any]:
                st = db.get_static(target_sym)
                strategy = create_strategy(req.strategy_type, name=req.strategy_type, params=merged_params)
                engine = BacktestEngine(
                    initial_capital=req.capital,
                    position_pct=req.position_pct,
                    slippage_bps=req.slippage_bps,
                    lot_size=st.lot_size if st else None,
                    cash_yield_annual=req.cash_yield_annual,
                )
                res = engine.run(
                    target_sym,
                    req.period,
                    target_bars,
                    strategy,
                    record_indicators=False,
                    initial_state=dict(batch_initial_state) if batch_initial_state else None,
                )
                return _serialize_backtest_result(res, params=merged_params, include_series=False)

            summaries.append(await asyncio.to_thread(_run_one))

        if not summaries and first_domain_err is not None:
            raise first_domain_err

        eff_metric = _rank_backtest_summaries(summaries, req.metric)
        return {
            "strategy_type": req.strategy_type,
            "params": merged_params,
            "metric": eff_metric,
            "best": summaries[0] if summaries else None,
            "results": summaries,
            "missing_symbols": missing,
            "synced_symbols": synced_symbols,
        }

    @app.post("/api/backtest/compare-strategies")
    async def run_backtest_compare_strategies(
        req: BacktestCompareStrategiesRequest,
    ) -> dict[str, Any]:
        sym = req.symbol.strip().upper()
        try:
            market = Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if req.strategy_types:
            raw_types = [s.strip().lower() for s in req.strategy_types if s and s.strip()]
            target_types = list(dict.fromkeys(raw_types))
        else:
            target_types = [
                key for key, cls in STRATEGY_REGISTRY.items() if cls.SUPPORTS_GRID
            ]

        if not target_types:
            raise HTTPException(status_code=400, detail="请至少选择一个策略进行横向对比。")

        bars, sync_info = await _load_or_auto_sync_bars(
            symbol=sym,
            period=req.period,
            session=req.session,
            adjust=req.adjust,
            start=req.start,
            end=req.end,
            days=req.days,
            auto_sync=req.auto_sync,
            refresh_latest=req.refresh_latest,
        )

        # Prepare optional macro / AI state only if requested
        macro_states: dict[str, dict[str, Any] | None] = {}
        for mk in _MACRO_STRATEGY_KEYS:
            if mk in target_types:
                macro_states[mk] = await asyncio.to_thread(_build_macro_initial_state, mk)

        ai_initial_state: dict[str, Any] | None = None
        ai_skip_reason: str | None = None
        if "ai_fusion" in target_types:
            ai_status = ai_svc.get_status()
            if not ai_status["configured"]:
                ai_skip_reason = ai_svc.provider.missing_config_hint()
            else:
                eff_model = (req.ai_model or "").strip() or ai_status["model"]
                eff_thinking = (req.ai_thinking_level or "").strip() or ai_status.get("thinking_level", "medium")
                news_items: list[dict[str, Any]] = []
                try:
                    news_items = await news_svc.get_news(sym, limit=30)
                except Exception:
                    news_items = []

                class _CompareAiEvaluator:
                    def evaluate_bar(self, **kwargs: Any):
                        return ai_svc.evaluate_bar(
                            model=eff_model,
                            thinking_level=eff_thinking,
                            **kwargs,
                        )

                ai_initial_state = {
                    "ai_evaluator": _CompareAiEvaluator(),
                    "news_items": news_items,
                    "ai_stats": {
                        "calls": 0,
                        "cache_hits": 0,
                        "buy_votes": 0,
                        "sell_votes": 0,
                        "hold_votes": 0,
                        "errors": 0,
                        "provider": ai_status["provider"],
                        "provider_label": ai_status["provider_label"],
                        "model": eff_model,
                        "thinking_level": eff_thinking,
                        "news_loaded": len(news_items),
                    },
                }

        def _run_all() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
            st = db.get_static(sym)
            lot_size = st.lot_size if st else None
            rows: list[dict[str, Any]] = []
            skipped: list[dict[str, str]] = []

            for strat_key in target_types:
                strat_cls = STRATEGY_REGISTRY.get(strat_key)
                if strat_cls is None:
                    skipped.append({"strategy_type": strat_key, "reason": f"未知策略类型 '{strat_key}'"})
                    continue
                if strat_key == "ai_fusion" and ai_skip_reason is not None:
                    skipped.append({"strategy_type": strat_key, "reason": ai_skip_reason})
                    continue
                if strat_key in _MACRO_STRATEGY_KEYS and macro_states.get(strat_key) is None:
                    skipped.append(
                        {"strategy_type": strat_key, "reason": "本地尚未同步对应的宏观归档数据"}
                    )
                    continue

                overrides = req.params_by_strategy.get(strat_key) or {}
                merged_params = {**strat_cls.default_params(), **overrides}
                if not _safe_validate_params(strat_cls, merged_params):
                    skipped.append({"strategy_type": strat_key, "reason": f"策略参数不合法: {merged_params}"})
                    continue

                strategy = create_strategy(strat_key, name=strat_key, params=merged_params)
                engine = BacktestEngine(
                    initial_capital=req.capital,
                    position_pct=req.position_pct,
                    slippage_bps=req.slippage_bps,
                    lot_size=lot_size,
                    cash_yield_annual=req.cash_yield_annual,
                )
                per_strat_state: dict[str, Any] | None = None
                if strat_key == "ai_fusion" and ai_initial_state is not None:
                    per_strat_state = ai_initial_state
                elif strat_key in _MACRO_STRATEGY_KEYS and macro_states.get(strat_key) is not None:
                    per_strat_state = dict(macro_states[strat_key] or {})
                res = engine.run(
                    sym,
                    req.period,
                    bars,
                    strategy,
                    record_indicators=False,
                    initial_state=per_strat_state,
                )
                summary_row = _serialize_backtest_result(res, params=merged_params, include_series=False)
                summary_row["strategy_type"] = strat_key
                summary_row["display_name"] = strat_cls.DISPLAY_NAME or strat_key
                summary_row["category"] = strat_cls.CATEGORY
                rows.append(summary_row)
            return rows, skipped

        rows, skipped = await asyncio.to_thread(_run_all)
        if not rows:
            detail = skipped[0]["reason"] if skipped else "无可执行策略。"
            raise HTTPException(status_code=400, detail=detail)

        eff_metric = _rank_backtest_summaries(rows, req.metric)
        payload: dict[str, Any] = {
            "symbol": sym,
            "market": market.value,
            "period": req.period.value,
            "metric": eff_metric,
            "bars_count": len(bars),
            "best": rows[0] if rows else None,
            "results": rows,
            "skipped": skipped,
        }
        if sync_info is not None:
            payload["sync_info"] = sync_info
        return payload

    @app.post("/api/backtest/grid")
    async def run_grid(req: GridSearchRequest) -> dict[str, Any]:
        sym = req.symbol.upper()
        try:
            Market.from_symbol(sym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        bars, sync_info = await _load_or_auto_sync_bars(
            symbol=sym,
            period=req.period,
            session=req.session,
            adjust=req.adjust,
            start=req.start,
            end=req.end,
            days=req.days,
            auto_sync=req.auto_sync,
            refresh_latest=req.refresh_latest,
        )

        grid_initial_state: dict[str, Any] | None = None
        grid_strat_key = req.strategy_type.lower().strip()
        if grid_strat_key in _MACRO_STRATEGY_KEYS:
            grid_initial_state = await asyncio.to_thread(_build_macro_initial_state, grid_strat_key)
            if grid_initial_state is None:
                raise HTTPException(
                    status_code=400,
                    detail="本地尚未同步对应的宏观归档数据，无法对该策略执行参数网格寻优。",
                )

        def _exec() -> dict[str, Any]:
            st = db.get_static(sym)
            try:
                grid_res = run_parameter_grid(
                    symbol=sym,
                    period=req.period,
                    bars=bars,
                    strategy_type=req.strategy_type,
                    base_params=req.base_params,
                    x_param=req.x_param,
                    x_values=req.x_values,
                    y_param=req.y_param,
                    y_values=req.y_values,
                    metric=req.metric,
                    initial_capital=req.capital,
                    position_pct=req.position_pct,
                    slippage_bps=req.slippage_bps,
                    cash_yield_annual=req.cash_yield_annual,
                    lot_size=st.lot_size if st else None,
                    initial_state=grid_initial_state,
                )
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            payload = {
                "symbol": grid_res.symbol,
                "market": grid_res.market.value,
                "period": grid_res.period.value,
                "strategy_type": grid_res.strategy_type,
                "metric": grid_res.metric,
                "x_param": grid_res.x_param,
                "x_values": grid_res.x_values,
                "y_param": grid_res.y_param,
                "y_values": grid_res.y_values,
                "bars_count": grid_res.bars_count,
                "total_combinations": grid_res.total_combinations,
                "evaluated_combinations": grid_res.evaluated_combinations,
                "skipped_combinations": grid_res.skipped_combinations,
                "elapsed_ms": grid_res.elapsed_ms,
                "best": asdict(grid_res.best) if grid_res.best else None,
                "cells": [asdict(c) for c in grid_res.cells],
            }
            if sync_info is not None:
                payload["sync_info"] = sync_info
            return payload

        return await asyncio.to_thread(_exec)

    @app.post("/api/backtest/portfolio")
    async def run_portfolio_backtest(req: PortfolioBacktestRequest) -> dict[str, Any]:
        strat_key = req.strategy_type.lower().strip()
        if strat_key not in STRATEGY_REGISTRY:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown strategy_type '{req.strategy_type}'. Available: {sorted(STRATEGY_REGISTRY)}",
            )
        strat_cls = STRATEGY_REGISTRY[strat_key]
        if strat_key == "ai_fusion":
            raise HTTPException(
                status_code=400,
                detail="多标的组合回测暂不支持 AI 融合策略，请选择确定性策略（如 300ETF 宏观资金流双引擎）。",
            )
        merged_params = {**strat_cls.default_params(), **req.params}
        if not _safe_validate_params(strat_cls, merged_params):
            raise HTTPException(status_code=400, detail=f"策略参数不合法: {merged_params}")

        port_initial_state: dict[str, Any] | None = None
        if strat_key in _MACRO_STRATEGY_KEYS:
            port_initial_state = await asyncio.to_thread(_build_macro_initial_state, strat_key)
            if port_initial_state is None:
                raise HTTPException(
                    status_code=400,
                    detail="本地尚未同步对应的宏观归档数据（300ETF占比 / M1 / 社融 / 国债利率），请先执行 Tushare 宏观归档同步。",
                )

        # Deduplicate & merge weights per symbol
        weight_by_sym: dict[str, float] = {}
        for item in req.allocations:
            sym = item.symbol.strip().upper()
            try:
                Market.from_symbol(sym)
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            weight_by_sym[sym] = weight_by_sym.get(sym, 0.0) + float(item.weight)

        if not weight_by_sym:
            raise HTTPException(status_code=400, detail="请至少配置一个有效标的。")

        if strat_key == "cross_asset_rotation":
            prem_map = await asyncio.to_thread(macro_store.get_etf_premium_map, list(weight_by_sym.keys()))
            if prem_map:
                port_initial_state = {"etf_premium_by_symbol": prem_map}

        bars_by_symbol: dict[str, list[Bar]] = {}
        synced_symbols: list[str] = []
        for sym in weight_by_sym:
            bars, sync_info = await _load_or_auto_sync_bars(
                symbol=sym,
                period=req.period,
                session=req.session,
                adjust=req.adjust,
                start=req.start,
                end=req.end,
                days=req.days,
                auto_sync=req.auto_sync,
            )
            bars_by_symbol[sym] = bars
            if sync_info is not None:
                synced_symbols.append(sym)

        # Align start to the latest first-bar timestamp across all basket assets so
        # every leg participates from day 1 with an apples-to-apples weighted benchmark.
        common_start_ts = max(b[0].timestamp for b in bars_by_symbol.values() if b)
        for sym, sym_bars in list(bars_by_symbol.items()):
            aligned = [b for b in sym_bars if b.timestamp >= common_start_ts]
            if not aligned:
                raise HTTPException(
                    status_code=400,
                    detail=f"标的 {sym} 与组合内其它标的在所选区间无重叠交易日。",
                )
            bars_by_symbol[sym] = aligned

        def _exec_portfolio() -> dict[str, Any]:
            allocs: list[PortfolioAllocation] = []
            strats: dict[str, Any] = {}
            for sym, w in weight_by_sym.items():
                st = db.get_static(sym)
                allocs.append(
                    PortfolioAllocation(
                        symbol=sym,
                        weight=w,
                        lot_size=st.lot_size if st else None,
                    )
                )
                strats[sym] = create_strategy(strat_key, name=strat_key, params=merged_params)

            engine = PortfolioBacktestEngine(
                initial_capital=req.capital,
                position_pct=req.position_pct,
                slippage_bps=req.slippage_bps,
                rebalance_days=req.rebalance_days,
                rebalance_drift_threshold=req.rebalance_drift_threshold,
                cash_yield_annual=req.cash_yield_annual,
            )
            port_res = engine.run(
                allocations=allocs,
                period=req.period,
                bars_by_symbol=bars_by_symbol,
                strategies_by_symbol=strats,
                strategy_label=strat_key,
                initial_state=port_initial_state,
                record_indicators=req.include_bars,
            )
            payload = _serialize_backtest_result(
                port_res.backtest,
                params=merged_params,
                include_series=True,
            )
            bars_payload: dict[str, list[dict[str, Any]]] = {}
            indicators_payload: dict[str, dict[str, Any]] = {}
            if req.include_bars:
                for sym, sym_bars in bars_by_symbol.items():
                    bars_payload[sym] = [_serialize_bar(b) for b in sym_bars]
                    sym_inds = port_res.indicators_by_symbol.get(sym) or {}
                    sym_panes = port_res.indicator_panes_by_symbol.get(sym) or {}
                    indicators_payload[sym] = {
                        ind_name: {
                            "pane": sym_panes.get(ind_name, "sub"),
                            "points": [{"time": int(ts.timestamp()), "value": val} for ts, val in series],
                        }
                        for ind_name, series in sym_inds.items()
                    }
            payload["portfolio"] = {
                "strategy_type": strat_key,
                "display_name": strat_cls.DISPLAY_NAME or strat_key,
                "rebalance_days": port_res.rebalance_days,
                "rebalance_drift_threshold": port_res.rebalance_drift_threshold,
                "position_pct": port_res.position_pct,
                "cash_yield_annual": port_res.cash_yield_annual,
                "avg_total_exposure_pct": port_res.avg_total_exposure_pct,
                "final_cash": port_res.final_cash,
                "final_cash_pct": port_res.final_cash_pct,
                "assets": [asdict(a) for a in port_res.asset_summaries],
                "synced_symbols": synced_symbols,
                "bars_by_symbol": bars_payload,
                "indicators_by_symbol": indicators_payload,
            }
            return payload

        return await asyncio.to_thread(_exec_portfolio)

    @app.get("/api/monitor/snapshot")
    async def monitor_snapshot(
        signal_limit: int = Query(default=100, ge=1, le=500),
        order_limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(_build_monitor_snapshot, signal_limit, order_limit)

    def _resolve_latest_local_price(symbol: str) -> tuple[float | None, str | None]:
        sym = symbol.upper()
        for per in (Period.MIN_1, Period.DAY):
            try:
                tail_df = data_store.load_bars_df(
                    sym,
                    per,
                    session=TradeSessionFilter.INTRADAY,
                    adjust=AdjustMode.NONE,
                )
                if not tail_df.is_empty():
                    last_row = tail_df.tail(1).to_dicts()[0]
                    return round(float(last_row["close"]), 4), last_row["timestamp"].isoformat()
            except Exception:
                continue
        return None, None

    def _build_paper_summary_local(trade_limit: int = 100) -> dict[str, Any]:
        s = auth_svc.settings
        raw_positions = db.list_paper_positions(only_open=False)
        raw_trades = db.list_paper_trades(limit=trade_limit)
        configured = runtime_mgr.list_monitor_strategies()
        recent_signals = db.list_signals(limit=250)
        builtin_meta = {m["type"]: m for m in list_strategy_metadata()}

        known_syms: set[str] = set()
        for p in raw_positions:
            known_syms.add(str(p["symbol"]).upper())
        for t in raw_trades:
            known_syms.add(str(t["symbol"]).upper())
        for cfg_st in configured:
            for sym in cfg_st.get("symbols") or []:
                known_syms.add(str(sym).upper())

        symbol_names = db.lookup_catalog_names(sorted(known_syms)) if known_syms else {}
        statics = {st.symbol.upper(): st for st in db.list_all_statics()}
        for sym in known_syms:
            if sym not in symbol_names:
                st = statics.get(sym)
                if st and (st.name_zh or st.name_en):
                    symbol_names[sym] = st.name_zh or st.name_en

        # Latest signal per strategy name
        latest_sig_by_strat: dict[str, dict[str, Any]] = {}
        for sig in recent_signals:
            sname = str(sig.get("strategy") or "")
            if sname and sname not in latest_sig_by_strat:
                latest_sig_by_strat[sname] = sig

        # Enrich positions with real-time / cached mark-to-market price
        price_cache: dict[str, tuple[float | None, str | None]] = {}
        positions: list[dict[str, Any]] = []
        ccy_agg: dict[str, dict[str, Any]] = {}

        def _get_ccy_bucket(ccy: str) -> dict[str, Any]:
            c = ccy.upper() or "USD"
            if c not in ccy_agg:
                ccy_agg[c] = {
                    "currency": c,
                    "open_positions": 0,
                    "market_value": 0.0,
                    "cost_value": 0.0,
                    "unrealized_pnl": 0.0,
                    "realized_pnl": 0.0,
                    "total_fees": 0.0,
                }
            return ccy_agg[c]

        for p in raw_positions:
            sym = str(p["symbol"]).upper()
            if sym not in price_cache:
                price_cache[sym] = _resolve_latest_local_price(sym)
            mtm_px, mtm_ts = price_cache[sym]
            qty = int(p.get("quantity") or 0)
            avg_cost = float(p.get("avg_cost") or 0.0)
            last_px = float(mtm_px if mtm_px is not None else (p.get("last_price") or avg_cost))
            cost_val = round(qty * avg_cost, 2) if qty > 0 else 0.0
            mkt_val = round(qty * last_px, 2) if qty > 0 else 0.0
            upnl = round((last_px - avg_cost) * qty, 2) if qty > 0 and avg_cost > 0 else 0.0
            upnl_pct = round((last_px / avg_cost - 1.0) * 100.0, 2) if qty > 0 and avg_cost > 0 else 0.0
            rpnl = round(float(p.get("realized_pnl") or 0.0), 2)
            fees = round(float(p.get("total_fees") or 0.0), 2)
            wins = int(p.get("wins") or 0)
            losses = int(p.get("losses") or 0)
            closed_n = wins + losses
            ccy = str(p.get("currency") or "USD").upper()

            bucket = _get_ccy_bucket(ccy)
            if qty > 0:
                bucket["open_positions"] += 1
                bucket["market_value"] += mkt_val
                bucket["cost_value"] += cost_val
                bucket["unrealized_pnl"] += upnl
            bucket["realized_pnl"] += rpnl
            bucket["total_fees"] += fees

            positions.append(
                {
                    "strategy": str(p["strategy"]),
                    "symbol": sym,
                    "symbol_name": symbol_names.get(sym, ""),
                    "market": str(p.get("market") or Market.from_symbol(sym).value),
                    "currency": ccy,
                    "quantity": qty,
                    "avg_cost": round(avg_cost, 4),
                    "last_price": round(last_px, 4),
                    "last_price_ts": mtm_ts or p.get("updated_at"),
                    "cost_value": cost_val,
                    "market_value": mkt_val,
                    "unrealized_pnl": upnl,
                    "unrealized_pnl_pct": upnl_pct,
                    "realized_pnl": rpnl,
                    "total_fees": fees,
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": round(wins / closed_n * 100.0, 1) if closed_n > 0 else None,
                    "entry_ts": p.get("entry_ts"),
                    "updated_at": p.get("updated_at"),
                }
            )

        trades: list[dict[str, Any]] = []
        trades_by_strat: dict[str, list[dict[str, Any]]] = {}
        for t in raw_trades:
            sym = str(t["symbol"]).upper()
            item = {
                "trade_id": str(t["trade_id"]),
                "strategy": str(t["strategy"]),
                "symbol": sym,
                "symbol_name": symbol_names.get(sym, ""),
                "market": str(t.get("market") or Market.from_symbol(sym).value),
                "currency": str(t.get("currency") or "USD").upper(),
                "side": str(t["side"]).upper(),
                "quantity": int(t.get("quantity") or 0),
                "fill_price": round(float(t.get("fill_price") or 0.0), 4),
                "notional": round(int(t.get("quantity") or 0) * float(t.get("fill_price") or 0.0), 2),
                "fees": round(float(t.get("fees") or 0.0), 4),
                "realized_pnl": round(float(t["realized_pnl"]), 2) if t.get("realized_pnl") is not None else None,
                "return_pct": round(float(t["return_pct"]), 2) if t.get("return_pct") is not None else None,
                "broker_order_id": t.get("broker_order_id"),
                "broker_status": str(t.get("broker_status") or "SHADOW_ONLY"),
                "reason": str(t.get("reason") or ""),
                "executed_at": str(t.get("executed_at") or ""),
            }
            trades.append(item)
            trades_by_strat.setdefault(item["strategy"], []).append(item)

        # Build per-strategy scorecard covering ALL configured strategies + any ledger-only strategies
        pos_by_strat: dict[str, list[dict[str, Any]]] = {}
        for pos in positions:
            pos_by_strat.setdefault(pos["strategy"], []).append(pos)

        strat_cfg_by_name = {str(st["name"]): st for st in configured}
        ordered_names: list[str] = [str(st["name"]) for st in configured]
        for extra_name in sorted(set(pos_by_strat.keys()) | set(trades_by_strat.keys())):
            if extra_name not in strat_cfg_by_name:
                ordered_names.append(extra_name)

        strategies_summary: list[dict[str, Any]] = []
        for sname in ordered_names:
            cfg_st = strat_cfg_by_name.get(sname)
            s_positions = pos_by_strat.get(sname, [])
            s_trades = trades_by_strat.get(sname, [])
            open_pos = [p for p in s_positions if p["quantity"] > 0]
            mv_by_ccy: dict[str, float] = {}
            upnl_by_ccy: dict[str, float] = {}
            rpnl_by_ccy: dict[str, float] = {}
            fees_by_ccy: dict[str, float] = {}
            wins = 0
            losses = 0
            for p in s_positions:
                c = p["currency"]
                if p["quantity"] > 0:
                    mv_by_ccy[c] = round(mv_by_ccy.get(c, 0.0) + p["market_value"], 2)
                    upnl_by_ccy[c] = round(upnl_by_ccy.get(c, 0.0) + p["unrealized_pnl"], 2)
                if p["realized_pnl"] != 0.0:
                    rpnl_by_ccy[c] = round(rpnl_by_ccy.get(c, 0.0) + p["realized_pnl"], 2)
                if p["total_fees"] != 0.0:
                    fees_by_ccy[c] = round(fees_by_ccy.get(c, 0.0) + p["total_fees"], 2)
                wins += p["wins"]
                losses += p["losses"]

            closed_n = wins + losses
            enabled = bool(cfg_st.get("enabled", False)) if cfg_st else False
            stype = str(cfg_st.get("strategy_type") or "") if cfg_st else ""
            meta = builtin_meta.get(stype, {})
            status = "holding" if open_pos else ("flat" if enabled else "disabled")
            last_sig = latest_sig_by_strat.get(sname)

            strategies_summary.append(
                {
                    "name": sname,
                    "strategy_type": stype,
                    "display_name": str(meta.get("display_name") or stype or sname),
                    "period": str(cfg_st.get("period") or "day") if cfg_st else "day",
                    "enabled": enabled,
                    "configured": cfg_st is not None,
                    "symbols": list(cfg_st.get("symbols") or []) if cfg_st else sorted({p["symbol"] for p in s_positions}),
                    "params": dict(cfg_st.get("params") or {}) if cfg_st else {},
                    "status": status,
                    "open_positions_count": len(open_pos),
                    "open_symbols": [p["symbol"] for p in open_pos],
                    "trades_count": len(s_trades),
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": round(wins / closed_n * 100.0, 1) if closed_n > 0 else None,
                    "market_value_by_ccy": mv_by_ccy,
                    "unrealized_pnl_by_ccy": upnl_by_ccy,
                    "realized_pnl_by_ccy": rpnl_by_ccy,
                    "fees_by_ccy": fees_by_ccy,
                    "last_trade_at": s_trades[0]["executed_at"] if s_trades else None,
                    "last_signal_at": last_sig.get("bar_ts") if last_sig else None,
                    "last_signal_side": last_sig.get("side") if last_sig else None,
                    "last_signal_symbol": last_sig.get("symbol") if last_sig else None,
                    "last_signal_price": last_sig.get("price") if last_sig else None,
                }
            )

        by_currency: list[dict[str, Any]] = []
        for c in sorted(ccy_agg.keys()):
            b = ccy_agg[c]
            cost_v = b["cost_value"]
            by_currency.append(
                {
                    "currency": c,
                    "open_positions": b["open_positions"],
                    "market_value": round(b["market_value"], 2),
                    "cost_value": round(cost_v, 2),
                    "unrealized_pnl": round(b["unrealized_pnl"], 2),
                    "unrealized_pnl_pct": round(b["unrealized_pnl"] / cost_v * 100.0, 2) if cost_v > 0 else 0.0,
                    "realized_pnl": round(b["realized_pnl"], 2),
                    "total_fees": round(b["total_fees"], 2),
                }
            )

        total_wins = sum(p["wins"] for p in positions)
        total_losses = sum(p["losses"] for p in positions)
        total_closed = total_wins + total_losses

        return {
            "server_time": datetime.now(timezone.utc).isoformat(),
            "execution_mode": s.cairn_execution_mode.value,
            "auth_mode": s.cairn_auth_mode,
            "runtime": runtime_mgr.get_status(),
            "totals": {
                "open_positions_count": sum(1 for p in positions if p["quantity"] > 0),
                "active_strategies_count": sum(1 for st in strategies_summary if st["enabled"]),
                "holding_strategies_count": sum(1 for st in strategies_summary if st["open_positions_count"] > 0),
                "trades_count": len(trades),
                "wins": total_wins,
                "losses": total_losses,
                "win_rate_pct": round(total_wins / total_closed * 100.0, 1) if total_closed > 0 else None,
                "by_currency": by_currency,
            },
            "strategies": strategies_summary,
            "positions": positions,
            "trades": trades,
            "symbol_names": symbol_names,
            "broker": {
                "status": "skipped",
                "message": "点击「同步券商模拟盘对账」可只读拉取长桥模拟盘资金、持仓与当日委托。",
                "channel": None,
                "balances": [],
                "positions": [],
                "today_orders": [],
            },
        }

    async def _fetch_broker_paper_snapshot(symbol_names: dict[str, str]) -> dict[str, Any]:
        s = auth_svc.settings
        if s.cairn_execution_mode != ExecutionMode.PAPER or s.cairn_auth_mode.lower().strip() != "token":
            return {
                "status": "not_paper_mode",
                "message": "当前非 Token 模拟盘模式（需 CAIRN_AUTH_MODE=token 且 CAIRN_EXECUTION_MODE=paper），为防止回显实盘资产已跳过券商拉取。",
                "channel": None,
                "balances": [],
                "positions": [],
                "today_orders": [],
            }

        async def _pull() -> dict[str, Any]:
            from longbridge.openapi import AsyncTradeContext
            from cairn.broker.auth import build_sdk_config_and_http

            sdk_cfg, _ = await build_sdk_config_and_http(
                s,
                use_http_pull=True,
                execution_mode=ExecutionMode.PAPER,
                allow_interactive_oauth=False,
            )
            loop = asyncio.get_running_loop()
            tctx = AsyncTradeContext.create(sdk_cfg, loop_=loop)
            pos_resp, bal_resp, ord_resp = await asyncio.gather(
                tctx.stock_positions(),
                tctx.account_balance(),
                tctx.today_orders(),
            )
            detected_channel: str | None = None
            broker_positions: list[dict[str, Any]] = []
            for ch in getattr(pos_resp, "channels", []):
                ch_name = str(getattr(ch, "account_channel", "") or "")
                if ch_name:
                    if "paper" not in ch_name.lower():
                        return {
                            "status": "blocked",
                            "message": f"安全拦截：检测到非模拟盘通道 '{ch_name}'，拒绝回显账户数据。",
                            "channel": None,
                            "balances": [],
                            "positions": [],
                            "today_orders": [],
                        }
                    detected_channel = ch_name
                for p in getattr(ch, "positions", []):
                    sym = str(p.symbol).upper()
                    qty = int(float(str(p.quantity)))
                    avail = int(float(str(p.available_quantity)))
                    cost = float(str(p.cost_price))
                    mtm_px, _ = await asyncio.to_thread(_resolve_latest_local_price, sym)
                    last_px = float(mtm_px) if mtm_px is not None else cost
                    mkt_val = round(qty * last_px, 2)
                    upnl = round((last_px - cost) * qty, 2) if cost > 0 else 0.0
                    upnl_pct = round((last_px / cost - 1.0) * 100.0, 2) if cost > 0 else 0.0
                    broker_positions.append(
                        {
                            "symbol": sym,
                            "symbol_name": str(getattr(p, "symbol_name", "") or symbol_names.get(sym, "")),
                            "market": Market.from_symbol(sym).value,
                            "currency": str(getattr(p, "currency", "") or "USD").upper(),
                            "quantity": qty,
                            "available_quantity": avail,
                            "cost_price": round(cost, 4),
                            "last_price": round(last_px, 4),
                            "market_value": mkt_val,
                            "unrealized_pnl": upnl,
                            "unrealized_pnl_pct": upnl_pct,
                        }
                    )

            balances: list[dict[str, Any]] = []
            for b in bal_resp or []:
                balances.append(
                    {
                        "currency": str(getattr(b, "currency", "") or "USD").upper(),
                        "total_cash": round(float(str(getattr(b, "total_cash", 0) or 0)), 2),
                        "net_assets": round(float(str(getattr(b, "net_assets", 0) or 0)), 2),
                        "buy_power": round(float(str(getattr(b, "buy_power", 0) or 0)), 2),
                    }
                )

            today_orders: list[dict[str, Any]] = []
            for o in ord_resp or []:
                sym = str(o.symbol).upper()
                side_str = str(getattr(o, "side", "")).rsplit(".", 1)[-1].upper()
                status_str = str(getattr(o, "status", "")).rsplit(".", 1)[-1]
                sub_at = getattr(o, "submitted_at", None)
                today_orders.append(
                    {
                        "order_id": str(o.order_id),
                        "symbol": sym,
                        "symbol_name": str(getattr(o, "stock_name", "") or symbol_names.get(sym, "")),
                        "side": side_str,
                        "quantity": int(float(str(getattr(o, "quantity", 0) or 0))),
                        "executed_quantity": int(float(str(getattr(o, "executed_quantity", 0) or 0))),
                        "price": round(float(str(getattr(o, "price", 0) or 0)), 4),
                        "executed_price": round(float(str(getattr(o, "executed_price", 0) or 0)), 4),
                        "status": status_str,
                        "submitted_at": sub_at.isoformat() if hasattr(sub_at, "isoformat") else str(sub_at or ""),
                    }
                )

            return {
                "status": "ok",
                "message": f"已只读同步长桥模拟盘（{detected_channel or 'lb_papertrading'}）",
                "channel": detected_channel or "lb_papertrading",
                "balances": balances,
                "positions": broker_positions,
                "today_orders": today_orders,
            }

        try:
            return await asyncio.wait_for(_pull(), timeout=6.0)
        except Exception as exc:
            return {
                "status": "error",
                "message": f"长桥模拟盘只读拉取失败: {exc}",
                "channel": None,
                "balances": [],
                "positions": [],
                "today_orders": [],
            }

    @app.get("/api/paper/summary")
    async def paper_summary(
        trade_limit: int = Query(default=100, ge=1, le=500),
        include_broker: bool = Query(default=False, description="是否同步只读拉取长桥模拟盘余额、持仓与当日委托"),
    ) -> dict[str, Any]:
        payload = await asyncio.to_thread(_build_paper_summary_local, trade_limit)
        if include_broker:
            payload["broker"] = await _fetch_broker_paper_snapshot(payload.get("symbol_names", {}))
        return payload

    @app.get("/api/watchlist")
    async def get_watchlist(
        market: str | None = Query(default=None, description="可选按市场过滤: HK | US | CN"),
    ) -> dict[str, Any]:
        mkt_enum: Market | None = None
        if market and market.strip():
            try:
                mkt_enum = Market(market.strip().upper())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效市场参数 '{market}'") from exc
        return await asyncio.to_thread(watchlist_svc.list_watchlist, market=mkt_enum)

    @app.post("/api/watchlist")
    async def add_watchlist_symbol(req: WatchlistAddRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                watchlist_svc.add_symbol,
                req.symbol,
                name=req.name,
                session=req.session,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/watchlist/batch")
    async def batch_add_watchlist_symbols(req: WatchlistBatchAddRequest) -> dict[str, Any]:
        try:
            res = await asyncio.to_thread(
                watchlist_svc.add_symbols,
                [{"symbol": it.symbol, "name": it.name} for it in req.items],
                session=req.session,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if res["added_count"] == 0 and res["already_exists_count"] == 0 and res["invalid_count"] > 0:
            reasons = "；".join(item["reason"] for item in res["invalid"][:3])
            raise HTTPException(status_code=400, detail=reasons)
        return res

    @app.post("/api/watchlist/batch-remove")
    async def batch_remove_watchlist_symbols(req: WatchlistBatchRemoveRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(watchlist_svc.remove_symbols, req.symbols)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/watchlist/{symbol}")
    async def delete_watchlist_symbol(symbol: str) -> dict[str, Any]:
        try:
            res = await asyncio.to_thread(watchlist_svc.remove_symbol, symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not res.get("removed"):
            raise HTTPException(status_code=404, detail=f"观察池中未找到标的 '{symbol.upper()}'")
        return res

    @app.post("/api/monitor/start")
    async def monitor_start(req: MonitorStartRequest) -> dict[str, Any]:
        """Start single-WS QuoteHub monitor in safe SIGNAL_ONLY mode (never places live orders from Web)."""
        try:
            return await runtime_mgr.start_monitor(
                mode=ExecutionMode.SIGNAL_ONLY,
                start_feishu_ws=req.start_feishu_ws,
                source="web",
                allow_interactive_oauth=False,
            )
        except CairnDomainError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动实时监控失败：{exc}") from exc

    @app.post("/api/monitor/stop")
    async def monitor_stop() -> dict[str, Any]:
        """Stop QuoteHub single-WS monitor while keeping independent Feishu/Weixin command bots alive."""
        return await runtime_mgr.stop_monitor(stop_feishu_ws=False)

    @app.post("/api/monitor/bot/start")
    async def monitor_bot_start() -> dict[str, Any]:
        try:
            return await runtime_mgr.start_feishu_bot(allow_interactive_oauth=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动飞书机器人失败：{exc}") from exc

    @app.post("/api/monitor/bot/stop")
    async def monitor_bot_stop() -> dict[str, Any]:
        return await runtime_mgr.stop_feishu_bot()

    @app.post("/api/monitor/notify-test")
    async def monitor_notify_test(req: NotifyTestRequest) -> dict[str, Any]:
        try:
            return await runtime_mgr.send_test_signal(
                symbol=req.symbol,
                channels=req.channels,
                feishu_target=req.feishu_target,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Unified Notification Channels (Feishu / Weixin / macOS) ---

    @app.get("/api/channels")
    async def get_channels() -> dict[str, Any]:
        return {"channels": runtime_mgr.list_channels_status()}

    @app.post("/api/channels/{channel_key}/toggle")
    async def toggle_channel(channel_key: str, req: ChannelToggleRequest) -> dict[str, Any]:
        try:
            channels = runtime_mgr.set_channel_enabled(channel_key, req.enabled)
            return {"channels": channels}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/channels/feishu/config")
    async def update_feishu_channel_config(req: FeishuChannelConfigRequest) -> dict[str, Any]:
        auth_svc.update_feishu_config(
            app_id=req.app_id,
            app_secret=req.app_secret,
            receive_id=req.receive_id,
            domain=req.domain,
        )
        runtime_mgr.refresh_live_dispatcher()
        return {
            "channels": runtime_mgr.list_channels_status(),
            "targets": runtime_mgr.list_feishu_targets(),
        }

    @app.get("/api/channels/feishu/targets")
    async def list_feishu_targets() -> dict[str, Any]:
        return {"targets": runtime_mgr.list_feishu_targets()}

    @app.post("/api/channels/feishu/targets")
    async def upsert_feishu_target(req: FeishuTargetUpsertRequest) -> dict[str, Any]:
        try:
            targets = runtime_mgr.upsert_feishu_target(
                receive_id=req.receive_id,
                name=req.name,
                receive_id_type=req.receive_id_type,
                enabled=req.enabled,
                strategies=req.strategies,
                receive_all=req.receive_all,
                receive_ops_alerts=req.receive_ops_alerts,
            )
            return {
                "targets": targets,
                "channels": runtime_mgr.list_channels_status(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/channels/feishu/targets/{receive_id}")
    async def delete_feishu_target(receive_id: str) -> dict[str, Any]:
        deleted, targets = runtime_mgr.delete_feishu_target(receive_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"未找到飞书推送目标 '{receive_id}'")
        return {
            "deleted": True,
            "receive_id": receive_id,
            "targets": targets,
            "channels": runtime_mgr.list_channels_status(),
        }

    @app.get("/api/channels/feishu/chats")
    async def discover_feishu_chats() -> dict[str, Any]:
        try:
            chats = await runtime_mgr.discover_feishu_chats()
            return {"chats": chats}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Dynamic Monitor Strategies (SQLite CRUD) ---

    @app.get("/api/monitor/strategies")
    async def list_monitor_strategies() -> dict[str, Any]:
        return {"strategies": runtime_mgr.list_monitor_strategies()}

    @app.post("/api/monitor/strategies")
    async def upsert_monitor_strategy(req: MonitorStrategyUpsertRequest) -> dict[str, Any]:
        try:
            saved = runtime_mgr.upsert_monitor_strategy(
                name=req.name,
                strategy_type=req.type,
                enabled=req.enabled,
                period=req.period,
                symbols=req.symbols,
                params=req.params,
                channels=req.channels,
                buy_only=req.buy_only,
                feishu_targets=req.feishu_targets,
            )
            monitor_sync = await runtime_mgr.sync_monitor_if_running()
            return {
                "strategy": saved,
                "strategies": runtime_mgr.list_monitor_strategies(),
                "feishu_targets": runtime_mgr.list_feishu_targets(),
                "runtime": runtime_mgr.get_status(),
                "monitor_sync": monitor_sync,
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/monitor/strategies/{name}")
    async def delete_monitor_strategy(name: str) -> dict[str, Any]:
        deleted = runtime_mgr.delete_monitor_strategy(name)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"未找到监控策略 '{name}'")
        monitor_sync = await runtime_mgr.sync_monitor_if_running()
        return {
            "deleted": True,
            "name": name,
            "strategies": runtime_mgr.list_monitor_strategies(),
            "runtime": runtime_mgr.get_status(),
            "monitor_sync": monitor_sync,
        }

    # --- Native Tencent Weixin iLink Channel (Zero OpenClaw dependency) ---

    @app.get("/api/weixin/status")
    async def weixin_status() -> dict[str, Any]:
        return runtime_mgr.weixin_bot.get_status()

    @app.post("/api/weixin/login/start")
    async def weixin_login_start(req: WeixinQrStartRequest) -> dict[str, Any]:
        try:
            return await runtime_mgr.weixin_bot.start_qr_login(force=req.force)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"获取微信登录二维码失败：{exc}") from exc

    @app.post("/api/weixin/login/verify")
    async def weixin_login_verify(req: WeixinVerifyCodeRequest) -> dict[str, Any]:
        try:
            return runtime_mgr.weixin_bot.submit_verify_code(req.code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/weixin/login/cancel")
    async def weixin_login_cancel() -> dict[str, Any]:
        return await runtime_mgr.weixin_bot.cancel_qr_login()

    @app.post("/api/weixin/logout")
    async def weixin_logout() -> dict[str, Any]:
        return await runtime_mgr.weixin_bot.logout()

    # --- Post-close D1 Macro All-Weather Signal Scanner & Scheduler ---

    @app.get("/api/ops/macro-signal")
    async def ops_macro_signal_status() -> dict[str, Any]:
        return await asyncio.to_thread(macro_signal_svc.get_status)

    @app.post("/api/ops/macro-signal/run")
    async def ops_macro_signal_run(req: MacroSignalRunRequest) -> dict[str, Any]:
        try:
            return await macro_signal_svc.run_scan(
                symbols=req.symbols,
                sync_data=req.sync_data,
                refresh_macro=req.refresh_macro,
                notify=req.notify,
                force_notify=req.force_notify,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"五维宏观信号巡检失败：{exc}") from exc

    @app.post("/api/ops/macro-signal/config")
    async def ops_macro_signal_config(req: MacroSignalConfigRequest) -> dict[str, Any]:
        try:
            auth_svc.update_macro_watch_config(symbols=req.symbols, buy_only=req.buy_only)
            # Keep primary DB `macro_all_weather` strategy in sync when legacy endpoint is called
            db_strats = runtime_mgr.list_monitor_strategies()
            macro_rows = [r for r in db_strats if r["type"] == "macro_all_weather"]
            target_name = macro_rows[0]["name"] if macro_rows else "macro_all_weather_d1"
            existing = macro_rows[0] if macro_rows else None
            runtime_mgr.upsert_monitor_strategy(
                name=target_name,
                strategy_type="macro_all_weather",
                enabled=existing["enabled"] if existing else True,
                period="day",
                symbols=req.symbols if req.symbols is not None else (existing["symbols"] if existing else ["159915.SZ"]),
                params=existing["params"] if existing else {},
                channels=existing["channels"] if existing else [],
                buy_only=req.buy_only if req.buy_only is not None else (existing["buy_only"] if existing else False),
            )
            return await asyncio.to_thread(macro_signal_svc.get_status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ops/macro-signal/schedule")
    async def ops_macro_signal_schedule(req: MacroSignalScheduleRequest) -> dict[str, Any]:
        try:
            if req.enabled:
                sched = await asyncio.to_thread(
                    macro_signal_svc.install_schedule, hour=req.hour, minute=req.minute
                )
            else:
                sched = await asyncio.to_thread(macro_signal_svc.uninstall_schedule)
            return {"schedule": sched, "status": await asyncio.to_thread(macro_signal_svc.get_status)}
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Google Drive Cloud Incremental Backup (rclone + macOS launchd, 0 AI) ---

    @app.get("/api/backup/status")
    async def backup_status(
        include_remote: bool = Query(default=False, description="是否向 Google Drive 实时查询剩余空间与云端体积"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(backup_svc.get_status, include_remote=include_remote)

    @app.post("/api/backup/run")
    async def backup_run(req: BackupRunRequest) -> dict[str, Any]:
        try:
            if req.background:
                return await asyncio.to_thread(
                    backup_svc.start_backup_background,
                    source="web",
                    remote=req.remote,
                    data_only=req.data_only,
                    mirror=req.mirror,
                    dry_run=req.dry_run,
                )
            return await asyncio.to_thread(
                backup_svc.run_backup,
                source="web",
                remote=req.remote,
                data_only=req.data_only,
                mirror=req.mirror,
                dry_run=req.dry_run,
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/backup/schedule")
    async def backup_schedule(req: BackupScheduleRequest) -> dict[str, Any]:
        try:
            sched = await asyncio.to_thread(
                backup_svc.configure_schedule,
                enabled=req.enabled,
                interval_hours=req.interval_hours,
                remote=req.remote,
                data_only=req.data_only,
            )
            return {
                "schedule": sched,
                "status": await asyncio.to_thread(backup_svc.get_status, include_remote=False),
            }
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/monitor/stream")
    async def monitor_stream(request: Request, interval: float = Query(default=3.0, ge=1.0, le=30.0)) -> StreamingResponse:
        async def _event_gen():
            try:
                while not shutdown_event.is_set():
                    if await request.is_disconnected():
                        break
                    snap = await asyncio.to_thread(_build_monitor_snapshot, 100, 100)
                    if shutdown_event.is_set():
                        break
                    payload = json.dumps(snap, ensure_ascii=False)
                    yield f"event: snapshot\ndata: {payload}\n\n"
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
                        break
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Static Frontend Hosting (SPA) ---
    index_html = static_dist / "index.html"
    assets_dir = static_dist / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    no_cache_headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        if index_html.exists():
            candidate = (static_dist / full_path).resolve()
            if full_path and candidate.is_file() and static_dist.resolve() in candidate.parents:
                return FileResponse(str(candidate))
            return FileResponse(str(index_html), headers=no_cache_headers)
        return HTMLResponse(
            status_code=200,
            content="""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><title>Cairn Web UI 未构建</title></head>
<body style="background:#090d16;color:#e2e8f0;font-family:-apple-system,sans-serif;padding:48px;max-width:680px;margin:0 auto;">
  <h2>Cairn Web 前端尚未构建</h2>
  <p style="color:#94a3b8;">后端 FastAPI 已就绪（<a href="/api/docs" style="color:#38bdf8;">/api/docs</a>）。请先在项目根目录构建前端：</p>
  <pre style="background:#0f1623;padding:16px;border-radius:8px;border:1px solid #1e293b;">pnpm --dir web install && pnpm --dir web build</pre>
  <p style="color:#94a3b8;">或开启前端开发热更新服务器：<code>pnpm --dir web dev</code></p>
</body>
</html>""",
        )

    return app
