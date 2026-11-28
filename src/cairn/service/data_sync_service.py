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
        universe_path: Path | None = None,
        syncer_factory: Callable[[], Awaitable[HistorySyncer]] | None = None,
        tushare_client_factory: Callable[[], TushareHttpClient] | None = None,
    ) -> None:
        self.auth_service = auth_service
        self.state_db = state_db
        self.store = store
        self.macro_store = macro_store or MacroDataStore(store.data_dir)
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
    def is_tushare_configured(self) -> bool:
        return self._tushare_client_factory is not None or bool(self._effective_tushare_token())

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
        if sync_metadata:
            try:
                await syncer.sync_corp_actions(symbol)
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

    def get_status(self) -> dict[str, Any]:
        """Return unified status snapshot across Longbridge, Tushare archive, and Catalog."""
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
        }
