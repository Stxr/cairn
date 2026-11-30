"""Unified inbound market-data ingestion service routing Longbridge, Tushare, and Catalog."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from longbridge.openapi import AsyncQuoteContext

from cairn.core.config import load_universe
from cairn.core.models import Market, Period, TradeSessionFilter
from cairn.data.catalog import CatalogSyncResult, sync_symbol_catalog
from cairn.data.integrity import BarGap, scan_store_1m_gaps
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import StateDatabase, make_history_kline_limiter
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import HistorySyncer, SyncReport
from cairn.data.tushare import (
    MacroDataStore,
    TushareError,
    TushareHttpClient,
    TushareSyncer,
    cairn_to_tushare_code,
    classify_cn_symbol,
)
from cairn.service.auth_service import AuthService

# Threshold beyond which CN 1m historical pulls auto-route to Tushare (Longbridge standard tier = 3yr)
CN_DEEP_1M_THRESHOLD_DAYS = 1130


class DataSource(str, Enum):
    AUTO = "auto"
    LONGBRIDGE = "longbridge"
    TUSHARE = "tushare"


def resolve_symbol_source(
    symbol: str,
    period: Period,
    *,
    source: DataSource = DataSource.AUTO,
    tushare_configured: bool = False,
    start_dt: datetime | None = None,
    now_utc: datetime | None = None,
) -> DataSource:
    """Resolve the optimal concrete provider (`longbridge` | `tushare`) for a symbol & period.

    Routing policy when `source == DataSource.AUTO`:
    - Daily bars (`Period.DAY`) for Tushare-mapped symbols -> `tushare` (0 Longbridge quota, 8y + adj_factor).
    - Deep CN 1m history (> ~3.1y) for CN stocks/ETFs -> `tushare` (8y coverage, skips cached recent windows).
    - All other requests (HK/US intraday, CN recent 1m/5m/15m/30m/1h, or Tushare unconfigured) -> `longbridge`.
    """
    if source == DataSource.LONGBRIDGE:
        return DataSource.LONGBRIDGE
    if source == DataSource.TUSHARE:
        return DataSource.TUSHARE

    if not tushare_configured:
        return DataSource.LONGBRIDGE

    sym = symbol.upper().strip()
    ts_code, market = cairn_to_tushare_code(sym)
    if ts_code is None:
        return DataSource.LONGBRIDGE

    if period == Period.DAY:
        return DataSource.TUSHARE

    if period == Period.MIN_1 and market == Market.CN and classify_cn_symbol(sym) != "index":
        if start_dt is not None:
            ref_now = now_utc or datetime.now(timezone.utc)
            s_utc = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt.astimezone(timezone.utc)
            if (ref_now - s_utc).days > CN_DEEP_1M_THRESHOLD_DAYS:
                return DataSource.TUSHARE

    return DataSource.LONGBRIDGE


class DataSyncService:
    """Single inbound data-sync orchestrator shared by CLI (`cairn sync`), Web API, and scripts.

    Unifies Longbridge HTTP (`HistorySyncer`) and Tushare HTTP (`TushareSyncer`) behind one
    cache-first interface writing into the same locked `MarketDataStore` + `StateDatabase`.
    """

    def __init__(
        self,
        *,
        auth_service: AuthService,
        state_db: StateDatabase,
        store: MarketDataStore,
        macro_store: MacroDataStore | None = None,
        ops_db: OpsLogDatabase | None = None,
        universe_path: Path | None = None,
        syncer_factory: Callable[[], Awaitable[HistorySyncer]] | None = None,
        tushare_client_factory: Callable[[], TushareHttpClient] | None = None,
    ) -> None:
        self.auth_service = auth_service
        self.state_db = state_db
        self.store = store
        self.macro_store = macro_store or MacroDataStore(store.data_dir, market_store=store)
        self.ops_db = ops_db or OpsLogDatabase(store.data_dir / "cairn_ops.sqlite")
        self.universe_path = universe_path or auth_service.settings.universe_file
        self._syncer_factory = syncer_factory
        self._tushare_client_factory = tushare_client_factory

        self._history_limiter = make_history_kline_limiter()
        self._lb_lock = asyncio.Lock()
        self._lb_syncer: HistorySyncer | None = None

    def reset_clients(self) -> None:
        """Clear cached provider clients after credential hot-reload."""
        self._lb_syncer = None

    def _effective_tushare_token(self) -> str:
        return self.auth_service.settings.tushare_token.strip() or os.environ.get("TUSHARE_TOKEN", "").strip()

    def _effective_tushare_url(self) -> str:
        return (
            self.auth_service.settings.tushare_http_url.strip()
            or os.environ.get("TUSHARE_HTTP_URL", "").strip()
            or "https://api.tushare.pro"
        )

    @property
    def has_tushare_token(self) -> bool:
        return self._tushare_client_factory is not None or bool(self._effective_tushare_token())

    @property
    def is_tushare_enabled(self) -> bool:
        return bool(self.auth_service.settings.tushare_enabled)

    @property
    def is_tushare_configured(self) -> bool:
        return self.has_tushare_token and self.is_tushare_enabled

    async def get_longbridge_syncer(self, *, allow_interactive_oauth: bool = False) -> HistorySyncer:
        """Lazily build HTTP-only Longbridge `HistorySyncer` (never steals `monitor`'s single WS)."""
        if self._lb_syncer is not None:
            return self._lb_syncer
        async with self._lb_lock:
            if self._lb_syncer is not None:
                return self._lb_syncer
            if self._syncer_factory is not None:
                syncer = await self._syncer_factory()
            else:
                sdk_cfg, http_cli = await self.auth_service.build_http_sdk_config(
                    allow_interactive_oauth=allow_interactive_oauth
                )
                qctx = AsyncQuoteContext.create(sdk_cfg)
                syncer = HistorySyncer(
                    quote_ctx=qctx,
                    store=self.store,
                    state_db=self.state_db,
                    quota_budget=self.auth_service.settings.cairn_monthly_quota_budget,
                    limiter=self._history_limiter,
                    http_client=http_cli,
                )
            self._lb_syncer = syncer
            return syncer

    def build_tushare_syncer(
        self,
        *,
        interval: float = 1.65,
        backoff: float = 65.0,
        max_retries: int = 6,
    ) -> TushareSyncer:
        if self._tushare_client_factory is not None:
            client = self._tushare_client_factory()
        else:
            token = self._effective_tushare_token()
            if not token:
                raise TushareError("未配置 TUSHARE_TOKEN，请在 ~/.cairn/.env 中配置后重试。")
            client = TushareHttpClient(
                token=token,
                http_url=self._effective_tushare_url(),
                min_interval_seconds=interval,
                rate_limit_backoff_seconds=backoff,
                max_retries=max_retries,
            )
        return TushareSyncer(
            client=client,
            store=self.store,
            state_db=self.state_db,
            macro=self.macro_store,
        )

    async def sync_symbol(
        self,
        *,
        symbol: str,
        period: Period,
        session: TradeSessionFilter = TradeSessionFilter.INTRADAY,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        force_refresh: bool = False,
        source: DataSource = DataSource.AUTO,
        allow_interactive_oauth: bool = False,
        sync_metadata: bool = True,
    ) -> SyncReport:
        """Cache-first sync for a single symbol, routed automatically across Longbridge & Tushare."""
        now_utc = datetime.now(timezone.utc)
        eff_end = end_dt or now_utc
        if start_dt is not None:
            eff_start = start_dt
        else:
            default_days = 15 if period.is_intraday else 365
            eff_start = eff_end - timedelta(days=default_days)

        # Preserve injected Longbridge test factory when caller didn't explicitly ask for Tushare
        tushare_ready = self.is_tushare_configured and not (
            self._syncer_factory is not None and self._tushare_client_factory is None and source == DataSource.AUTO
        )
        chosen = resolve_symbol_source(
            symbol,
            period,
            source=source,
            tushare_configured=tushare_ready,
            start_dt=eff_start,
            now_utc=now_utc,
        )

        if chosen == DataSource.TUSHARE:
            try:
                ts_syncer = self.build_tushare_syncer()
                return await asyncio.to_thread(
                    ts_syncer.sync_symbol,
                    symbol=symbol,
                    period=period,
                    start_dt=eff_start,
                    end_dt=eff_end,
                    session=session,
                    force_refresh=force_refresh,
                )
            except Exception:
                if source == DataSource.TUSHARE:
                    raise
                # AUTO mode gracefully falls back to Longbridge when Tushare is unavailable/unsupported

        syncer = await self.get_longbridge_syncer(allow_interactive_oauth=allow_interactive_oauth)
        if sync_metadata:
            try:
                await syncer.sync_static_info([symbol])
            except Exception:
                pass
        rep = await syncer.sync_symbol(
            symbol=symbol,
            period=period,
            start_dt=eff_start,
            end_dt=eff_end,
            session=session,
            force_refresh=force_refresh,
        )
        if sync_metadata and (not rep.cache_hit_only or not self.state_db.get_corp_actions(symbol)):
            try:
                await syncer.sync_corp_actions(symbol, session=session)
            except Exception:
                pass
        return rep

    def run_tushare_archive(
        self,
        *,
        phases: set[str] | None = None,
        years: int = 8,
        min_years: int = 8,
        interval: float = 1.65,
        backoff: float = 65.0,
        universe_path: Path | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run the resumable multi-phase Tushare archive sync (Phases 1..6)."""
        uni = load_universe(universe_path or self.universe_path)
        cn_symbols = [s for s, m, _, _ in uni.all_symbols() if m == Market.CN]
        hk_us_symbols = [s for s, m, _, _ in uni.all_symbols() if m in (Market.HK, Market.US)]
        ts_syncer = self.build_tushare_syncer(interval=interval, backoff=backoff)
        return ts_syncer.run_archive_phases(
            cn_symbols=cn_symbols,
            hk_us_symbols=hk_us_symbols,
            phases=phases,
            years=years,
            min_years=min_years,
            log_cb=log_cb,
        )

    def repair_split_cliffs(
        self,
        *,
        symbols: list[str] | None = None,
        markets: tuple[Market, ...] = (Market.US, Market.HK),
        include_dividends: bool = False,
        interval: float = 2.0,
        backoff: float = 65.0,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Reconcile US/HK split-splice cliffs in local cache and persist exact CorpActions."""
        ts_syncer = self.build_tushare_syncer(interval=interval, backoff=backoff)
        return ts_syncer.repair_split_cliffs(
            symbols=symbols,
            markets=markets,
            include_dividends=include_dividends,
            log_cb=log_cb,
        )

    def sync_us_research_archive(
        self,
        *,
        scopes: set[str] | None = None,
        stock_symbols: list[str] | None = None,
        start_date: str = "20150101",
        force_refresh: bool = False,
        interval: float = 2.0,
        backoff: float = 65.0,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run resumable US macro, sector/cross-asset ETF, and US fundamental Tushare archive sync."""
        ts_syncer = self.build_tushare_syncer(interval=interval, backoff=backoff)
        return ts_syncer.sync_us_research_archive(
            scopes=scopes,
            stock_symbols=stock_symbols,
            start_date=start_date,
            force_refresh=force_refresh,
            log_cb=log_cb,
        )

    async def sync_catalog(
        self,
        *,
        markets: tuple[str, ...] = ("CN", "HK", "US"),
        universe_path: Path | None = None,
    ) -> CatalogSyncResult:
        """Unified symbol catalog refresh (zero Longbridge quota), shared by CLI, Web, and Ops."""
        return await sync_symbol_catalog(
            self.state_db,
            markets=markets,
            universe_path=universe_path or self.universe_path,
        )

    def _resolve_target_symbols(
        self,
        *,
        markets: set[Market] | None = None,
        symbols: list[str] | None = None,
        universe_path: Path | None = None,
    ) -> list[tuple[str, Market, TradeSessionFilter]]:
        if symbols:
            out: list[tuple[str, Market, TradeSessionFilter]] = []
            for raw in symbols:
                sym = raw.strip().upper()
                if not sym:
                    continue
                mkt = Market.from_symbol(sym)
                if markets and mkt not in markets:
                    continue
                out.append((sym, mkt, TradeSessionFilter.INTRADAY))
            return out
        uni = load_universe(universe_path or self.universe_path)
        return [
            (sym, mkt, sess)
            for sym, mkt, sess, _ in uni.all_symbols()
            if not markets or mkt in markets
        ]

    def audit_gaps(
        self,
        *,
        markets: set[Market] | None = None,
        symbols: list[str] | None = None,
        lookback_days: int = 14,
        include_verified: bool = False,
        universe_path: Path | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Scan local 1m Parquet cache for missing minutes / power-outage holes & missing trading days."""
        targets = self._resolve_target_symbols(
            markets=markets,
            symbols=symbols,
            universe_path=universe_path,
        )
        verified_keys = set() if include_verified else self.ops_db.get_verified_gap_keys()
        return scan_store_1m_gaps(
            self.store,
            targets,
            lookback_days=lookback_days,
            now_utc=now_utc,
            verified_gap_keys=verified_keys,
        )

    async def repair_symbol_day_gaps(
        self,
        *,
        symbol: str,
        gaps: list[BarGap],
        allow_interactive_oauth: bool = False,
    ) -> dict[str, Any]:
        """Repair one `(symbol, trade_date)` cluster of 1m gaps in a single Longbridge range call.

        Marks gaps that remain empty upstream (zero-trade minute or trading halt) in
        `cairn_ops.sqlite.verified_gaps` so subsequent daily audits skip them automatically.
        """
        if not gaps:
            return {
                "symbol": symbol.upper(),
                "trade_date": "",
                "api_calls": 0,
                "bars_added": 0,
                "repaired_gaps": 0,
                "verified_empty_gaps": 0,
            }

        sym = symbol.upper()
        sess = gaps[0].session
        win_start = min(g.start_ts for g in gaps)
        win_end = max(g.end_ts for g in gaps)

        # Snapshot existing timestamps in `[win_start, win_end]` before repair
        before_df = self.store.load_bars_df(sym, Period.MIN_1, start=win_start, end=win_end, session=sess)
        before_ts = set(before_df["timestamp"].to_list()) if not before_df.is_empty() else set()

        syncer = await self.get_longbridge_syncer(allow_interactive_oauth=allow_interactive_oauth)
        rep = await syncer.sync_range(
            symbol=sym,
            period=Period.MIN_1,
            start_dt=win_start,
            end_dt=win_end,
            session=sess,
        )

        after_df = self.store.load_bars_df(sym, Period.MIN_1, start=win_start, end=win_end, session=sess)
        after_ts = set(after_df["timestamp"].to_list()) if not after_df.is_empty() else set()
        newly_added = after_ts - before_ts

        repaired_gaps = 0
        verified_empty_gaps = 0
        for g in gaps:
            filled_in_gap = [ts for ts in newly_added if g.start_ts <= ts <= g.end_ts]
            if filled_in_gap:
                repaired_gaps += 1
                # If only partially filled, remaining missing minutes will be checked on next scan;
                # if completely filled, it disappears naturally on next scan.
            else:
                # Upstream returned cleanly for this historical range yet contained zero bars in [start_ts, end_ts]
                verified_empty_gaps += 1
                self.ops_db.mark_verified_gap(
                    gap_key=g.gap_key,
                    symbol=g.symbol,
                    period=g.period.value,
                    session=g.session.value,
                    trade_date=g.trade_date,
                    start_ts=g.start_ts.isoformat(),
                    end_ts=g.end_ts.isoformat(),
                    reason="upstream_empty_after_repair",
                )

        return {
            "symbol": sym,
            "trade_date": gaps[0].trade_date,
            "api_calls": rep.api_calls,
            "bars_added": len(newly_added),
            "repaired_gaps": repaired_gaps,
            "verified_empty_gaps": verified_empty_gaps,
        }

    def get_status(self) -> dict[str, Any]:
        """Return unified status snapshot across Longbridge, Tushare archive, Catalog, and Integrity."""
        s = self.auth_service.settings
        quota_rows = self.state_db.get_month_symbols()
        cov_rows = self.state_db.list_sync_coverage()
        disk_mb = round(self.store.disk_usage_bytes() / (1024 * 1024), 2)

        raw_ts = self.macro_store.read_sync_state()
        keys = raw_ts.get("completed_keys") or []
        stats = raw_ts.get("stats") or {}
        failed = raw_ts.get("failed_keys") or {}

        return {
            "longbridge": {
                "auth_ready": self.auth_service.get_status()["ready"],
                "quota": {
                    "month": self.state_db.current_month_key(),
                    "used": len(quota_rows),
                    "budget": s.cairn_monthly_quota_budget,
                    "official_cap": 400,
                },
                "cached_series_count": len(cov_rows),
                "disk_usage_mb": disk_mb,
            },
            "tushare": {
                "configured": self.is_tushare_configured,
                "enabled": self.is_tushare_enabled,
                "token_configured": self.has_tushare_token,
                "http_url": self._effective_tushare_url(),
                "current_phase": raw_ts.get("current_phase"),
                "updated_at": raw_ts.get("updated_at"),
                "progress": {
                    "p1": sum(k.startswith("p1:") for k in keys),
                    "p2": sum(k.startswith("p2:") for k in keys),
                    "p3_day": sum(k.startswith("p3:cn_day:") for k in keys),
                    "p3_adj": sum(k.startswith("p3:cn_adj:") for k in keys),
                    "p4": sum(k.startswith("p4:") for k in keys),
                    "p5": sum(k.startswith("p5:") for k in keys),
                    "p6_done": sum(k.startswith("p6:1m_done:") for k in keys),
                },
                "bars_saved": int(stats.get("bars_saved", 0)),
                "rate_limit_hits": int(stats.get("rate_limit_hits", 0)),
                "failed_count": len(failed),
            },
            "catalog": self.state_db.get_catalog_stats(),
            "integrity": {
                "verified_gaps_count": self.ops_db.count_verified_gaps(),
            },
        }
