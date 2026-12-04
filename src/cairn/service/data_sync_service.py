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
from cairn.data.cn_macro_free import refresh_cn_macro_free
from cairn.data.integrity import BarGap, scan_store_1m_gaps
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import StateDatabase, make_history_kline_limiter
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.syncer import HistorySyncer, SyncReport
from cairn.data.tushare import (
    TOP_CSI300_ETFS,
    MacroDataStore,
    TushareError,
    TushareHttpClient,
    TushareSyncer,
    cairn_to_tushare_code,
    classify_cn_symbol,
)
from cairn.data.us_macro_free import refresh_fomc_statements_free, refresh_us_macro_free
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


def _parse_session_filter(raw: str | None) -> TradeSessionFilter:
    val = (raw or "").strip().lower()
    if val == TradeSessionFilter.ALL.value:
        return TradeSessionFilter.ALL
    return TradeSessionFilter.INTRADAY


def resolve_background_sync_targets(
    state_db: StateDatabase,
    universe_path: Path,
    *,
    markets: set[Market] | None = None,
    symbols: list[str] | None = None,
    include_cached_1m: bool = True,
    include_strategies: bool = True,
) -> list[tuple[str, Market, TradeSessionFilter]]:
    """Resolve background data-warehouse sync targets decoupled from the live-monitor watchlist.

    - If explicit `symbols` are passed, only those symbols are returned.
    - Otherwise returns the deduplicated union of:
      1. Watchlist (`universe.yaml`, preserving configured session);
      2. Enabled strategies in `monitor_strategies` (e.g., D1 macro `GLD.US`);
      3. Already-cached `1m` research corpus in `sync_coverage` (keeps the ~380-symbol
         local warehouse fresh in background even when `universe.yaml` is kept minimal
         for a focused live-monitor dashboard, without consuming Longbridge quota on
         Tushare-only `day` ETFs).
    """
    if symbols:
        out: list[tuple[str, Market, TradeSessionFilter]] = []
        seen: set[str] = set()
        for raw in symbols:
            sym = raw.strip().upper()
            if not sym or sym in seen:
                continue
            mkt = Market.from_symbol(sym)
            if markets and mkt not in markets:
                continue
            seen.add(sym)
            out.append((sym, mkt, TradeSessionFilter.INTRADAY))
        return out

    targets: list[tuple[str, Market, TradeSessionFilter]] = []
    seen_syms: set[str] = set()

    def _add(sym_raw: str, sess: TradeSessionFilter = TradeSessionFilter.INTRADAY) -> None:
        sym = sym_raw.strip().upper()
        if not sym or sym in seen_syms:
            return
        try:
            mkt = Market.from_symbol(sym)
        except ValueError:
            return
        if markets and mkt not in markets:
            return
        seen_syms.add(sym)
        targets.append((sym, mkt, sess))

    # 1. Watchlist (universe.yaml)
    try:
        uni = load_universe(universe_path)
        for sym, _mkt, sess, _ in uni.all_symbols():
            _add(sym, sess)
    except Exception:
        pass

    # 2. Enabled strategies (monitor_strategies — includes D1 macro symbols like GLD.US)
    if include_strategies:
        try:
            for st in state_db.list_monitor_strategies():
                if not st.get("enabled"):
                    continue
                for sym in st.get("symbols") or []:
                    _add(str(sym), TradeSessionFilter.INTRADAY)
        except Exception:
            pass

    # 3. Cached 1m research corpus (sync_coverage where period='1m')
    if include_cached_1m:
        try:
            for row in state_db.list_sync_coverage():
                if str(row.get("period") or "").lower() != Period.MIN_1.value:
                    continue
                _add(str(row.get("symbol") or ""), _parse_session_filter(row.get("session")))
        except Exception:
            pass

    return targets


def resolve_day_only_cn_targets(
    state_db: StateDatabase,
    *,
    exclude_symbols: set[str] | None = None,
) -> list[str]:
    """Return CN symbols cached with `day` bars only (no `1m` coverage — e.g. Tushare ETFs)."""
    excl = {s.upper() for s in (exclude_symbols or set())}
    has_1m: set[str] = set()
    has_day: list[str] = []
    seen_day: set[str] = set()
    try:
        rows = state_db.list_sync_coverage()
    except Exception:
        return []
    for row in rows:
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        period = str(row.get("period") or "").lower()
        if period == Period.MIN_1.value:
            has_1m.add(sym)
        elif period == Period.DAY.value and sym not in seen_day:
            try:
                if Market.from_symbol(sym) == Market.CN:
                    seen_day.add(sym)
                    has_day.append(sym)
            except ValueError:
                pass
    return [s for s in has_day if s not in has_1m and s not in excl]


def summarize_background_sync_corpus(
    state_db: StateDatabase,
    universe_path: Path,
    *,
    quota_budget: int = 390,
) -> dict[str, Any]:
    """Summarize the decoupled background sync pool vs. the live-monitor watchlist."""
    watchlist_syms: set[str] = set()
    try:
        uni = load_universe(universe_path)
        watchlist_syms = {sym.upper() for sym, _, _, _ in uni.all_symbols()}
    except Exception:
        pass

    strategy_syms: set[str] = set()
    try:
        for st in state_db.list_monitor_strategies():
            if st.get("enabled"):
                for sym in st.get("symbols") or []:
                    clean = str(sym).strip().upper()
                    if clean:
                        strategy_syms.add(clean)
    except Exception:
        pass

    cached_1m_syms: set[str] = set()
    try:
        for row in state_db.list_sync_coverage():
            if str(row.get("period") or "").lower() == Period.MIN_1.value:
                clean = str(row.get("symbol") or "").strip().upper()
                if clean:
                    cached_1m_syms.add(clean)
    except Exception:
        pass

    targets = resolve_background_sync_targets(state_db, universe_path)
    by_market = {"CN": 0, "HK": 0, "US": 0}
    for _sym, mkt, _sess in targets:
        by_market[mkt.value] = by_market.get(mkt.value, 0) + 1

    day_only_cn = resolve_day_only_cn_targets(
        state_db,
        exclude_symbols={s for s, _, _ in targets},
    )

    return {
        "total_symbols": len(targets),
        "by_market": by_market,
        "watchlist_count": len(watchlist_syms),
        "strategy_count": len(strategy_syms),
        "cached_1m_count": len(cached_1m_syms),
        "day_only_tushare_count": len(day_only_cn),
        "day_only_tushare_symbols": day_only_cn,
        "monthly_quota_budget": quota_budget,
        "decoupled_from_watchlist": True,
    }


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

    async def refresh_macro_datasets(
        self,
        *,
        scopes: set[str] | None = None,
        lookback_days: int = 20,
        include_daily_basic: bool = True,
        include_free: bool = True,
        include_tushare: bool = True,
        sync_csi300_bars: bool = False,
        interval: float = 1.65,
        backoff: float = 65.0,
        log_cb: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Incrementally refresh `MacroDataStore` datasets across free public endpoints + Tushare.

        Runs free public refreshers first (so Cairn stays functional even when Tushare is disabled),
        then overlays full-column Tushare incremental updates (e.g. `float_mv`, `fund_share`,
        `fund_nav`, `SF_MONTH`, `sw_daily`, `daily_basic`, `us_daily_adj`) when Tushare is enabled.
        """
        eff_scopes = {s.strip().lower() for s in (scopes or {"cn", "us"}) if s and s.strip()}
        if not eff_scopes:
            eff_scopes = {"cn", "us"}

        free_out: dict[str, Any] = {}
        tushare_out: dict[str, Any] = {"skipped": True}
        bars_out: dict[str, str] = {}
        errors: dict[str, str] = {}

        # 1) Tushare full-column incremental refresh first (when enabled & configured)
        if include_tushare and self.is_tushare_configured:
            try:
                ts_syncer = self.build_tushare_syncer(interval=interval, backoff=backoff)
                tushare_out = await asyncio.to_thread(
                    ts_syncer.sync_macro_incremental,
                    scopes=eff_scopes,
                    lookback_days=lookback_days,
                    include_daily_basic=include_daily_basic,
                    log_cb=log_cb,
                )
                for k, msg in (tushare_out.get("errors") or {}).items():
                    errors[f"tushare:{k}"] = str(msg)
            except Exception as exc:
                tushare_out = {"skipped": False, "error": str(exc)}
                errors["tushare"] = str(exc)
        else:
            tushare_out = {
                "skipped": True,
                "reason": "tushare_auth_short_circuited" if not include_tushare else "tushare_not_configured_or_disabled",
            }

        # 2) Free public refreshers (0-token fallback & daily fill for anything Tushare missed/skipped)
        if include_free:
            if "cn" in eff_scopes or "csi300" in eff_scopes:
                try:
                    free_cn = await asyncio.to_thread(
                        refresh_cn_macro_free, self.macro_store, lookback_days=max(lookback_days, 30)
                    )
                    free_out["cn"] = free_cn
                    for k, msg in (free_cn.get("errors") or {}).items():
                        errors[f"free_cn:{k}"] = str(msg)
                except Exception as exc:
                    free_out["cn"] = {"errors": {"refresh": str(exc)}}
                    errors["free_cn"] = str(exc)

            if "us" in eff_scopes:
                try:
                    free_us = await asyncio.to_thread(refresh_us_macro_free, self.macro_store)
                    free_out["us"] = free_us
                    for k, msg in (free_us.get("errors") or {}).items():
                        errors[f"free_us:{k}"] = str(msg)
                except Exception as exc:
                    free_out["us"] = {"errors": {"refresh": str(exc)}}
                    errors["free_us"] = str(exc)

                try:
                    free_fomc = await asyncio.to_thread(
                        refresh_fomc_statements_free,
                        self.macro_store,
                        include_historical=False,
                    )
                    free_out["fomc"] = free_fomc
                    for k, msg in (free_fomc.get("errors") or {}).items():
                        errors[f"free_fomc:{k}"] = str(msg)
                except Exception as exc:
                    free_out["fomc"] = {"errors": {"refresh": str(exc)}}
                    errors["free_fomc"] = str(exc)

        # 3) Optional: refresh daily bars for CSI 300 index + Top-4 CSI 300 ETFs
        if sync_csi300_bars:
            now_utc = datetime.now(timezone.utc)
            bar_start = now_utc - timedelta(days=max(lookback_days, 15))
            csi_syms = ["000300.SH", *[e["ts_code"] for e in TOP_CSI300_ETFS]]
            for sym in csi_syms:
                try:
                    rep = await self.sync_symbol(
                        symbol=sym,
                        period=Period.DAY,
                        start_dt=bar_start,
                        end_dt=now_utc,
                        source=DataSource.AUTO,
                        allow_interactive_oauth=False,
                        sync_metadata=False,
                    )
                    bars_out[sym] = f"{rep.source}:+{rep.fetched_bars}"
                except Exception as exc:
                    bars_out[sym] = f"error:{exc}"
                    errors[f"bars:{sym}"] = str(exc)

        free_tables = 0
        free_rows = 0
        for bucket in free_out.values():
            if not isinstance(bucket, dict):
                continue
            for v in (bucket.get("updated") or {}).values():
                if isinstance(v, (int, float)) and v > 0:
                    free_tables += 1
                    free_rows += int(v)
            for v in (bucket.get("treasury_fallback_added") or {}).values():
                if isinstance(v, (int, float)) and v > 0:
                    free_tables += 1
                    free_rows += int(v)
            if isinstance(bucket.get("added"), int) and bucket["added"] > 0:
                free_tables += 1
                free_rows += int(bucket["added"])

        ts_tables = int(tushare_out.get("updated_tables", 0)) if isinstance(tushare_out, dict) else 0
        ts_rows = int(tushare_out.get("rows_upserted", 0)) if isinstance(tushare_out, dict) else 0

        return {
            "scopes": sorted(eff_scopes),
            "free": free_out,
            "tushare": tushare_out,
            "bars_synced": bars_out,
            "errors": errors,
            "updated_tables": ts_tables + free_tables,
            "rows_upserted": ts_rows + free_rows,
            "freshness": self.macro_store.get_freshness_summary(),
        }

    def get_freshness_report(self) -> dict[str, Any]:
        """Return unified local data freshness across `MarketDataStore` bars and `MacroDataStore`."""
        cov_rows = self.state_db.list_sync_coverage()
        bars_by_market: dict[str, dict[str, Any]] = {}
        stale_bar_examples: list[dict[str, str]] = []

        # Track latest local trade date per (market, period)
        grouped: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for row in cov_rows:
            sym = str(row.get("symbol") or "").upper()
            period = str(row.get("period") or "").lower()
            latest_raw = str(row.get("latest_ts") or "")
            if not sym or not latest_raw or period not in (Period.MIN_1.value, Period.DAY.value):
                continue
            try:
                mkt = Market.from_symbol(sym)
                dt = datetime.fromisoformat(latest_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                local_d = dt.astimezone(MARKET_TIMEZONES[mkt]).strftime("%Y-%m-%d")
            except Exception:
                continue
            grouped.setdefault((mkt.value, period), []).append((sym, local_d))

        for (mkt_v, period), items in sorted(grouped.items()):
            dates = [d for _, d in items]
            max_d = max(dates)
            min_d = min(dates)
            lagging = [(s, d) for s, d in items if d < max_d]
            bars_by_market[f"{mkt_v}:{period}"] = {
                "count": len(items),
                "min_latest": min_d,
                "max_latest": max_d,
                "lagging_count": len(lagging),
            }
            for s, d in lagging[:10]:
                stale_bar_examples.append({"symbol": s, "period": period, "latest_date": d, "expected_max": max_d})

        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "bars": bars_by_market,
            "lagging_bar_samples": stale_bar_examples[:30],
            "macro": self.macro_store.get_freshness_summary(),
        }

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
        return resolve_background_sync_targets(
            self.state_db,
            universe_path or self.universe_path,
            markets=markets,
            symbols=symbols,
        )

    def get_background_sync_corpus_summary(self, *, universe_path: Path | None = None) -> dict[str, Any]:
        return summarize_background_sync_corpus(
            self.state_db,
            universe_path or self.universe_path,
            quota_budget=self.auth_service.settings.cairn_monthly_quota_budget,
        )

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
