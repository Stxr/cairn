#!/usr/bin/env python3
"""Resumable, rate-limited Tushare archive puller for Cairn.

Executes in strict priority order with polite pacing (~1.6s/req, ~37 req/min)
and automatic 65s backoff on 429 rate limits, persisting state after every unit
of work so interruptions never lose progress:

  Phase 1: CSI 300 & broad indices dailybasic/daily + Top 4 CSI 300 ETFs & 4 flagship ETFs (2012~today)
  Phase 2: Macro flows (moneyflow_hsgt + margin, 2015~today)
  Phase 3: All CN universe symbols x 8y daily bars + adj_factor (saved into Cairn MarketDataStore)
  Phase 4: All HK & US universe symbols x 8y daily bars (saved into Cairn MarketDataStore)
  Phase 5: All CN universe stocks x 8y daily_basic valuation/MV factors
  Phase 6: CN universe 1m bars via stk_mins (8y chunked, prioritized ETFs & core stocks first)

Usage:
  uv run python scripts/sync_tushare_archive.py
  uv run python scripts/sync_tushare_archive.py --phases 1,2,3,4,5
  uv run python scripts/sync_tushare_archive.py --phases 6 --min-years 8
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cairn.core.config import load_settings, load_universe
from cairn.core.models import Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import (
    EXTRA_BROAD_INDICES,
    EXTRA_FLAGSHIP_ETFS,
    TOP_CSI300_ETFS,
    MacroDataStore,
    TushareError,
    TushareHttpClient,
    adj_factors_to_corp_actions,
    cairn_to_tushare_code,
    classify_cn_symbol,
    tushare_daily_to_bars,
    tushare_mins_to_bars,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class SyncState:
    """Atomic JSON checkpoint so long archive pulls resume seamlessly."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "current_phase": None,
            "completed_keys": [],
            "failed_keys": {},
            "stats": {"requests": 0, "rate_limit_hits": 0, "bars_saved": 0},
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass
        self._done: set[str] = set(self.data.get("completed_keys") or [])

    def is_done(self, key: str) -> bool:
        return key in self._done

    def mark_done(self, key: str, client: TushareHttpClient, bars_added: int = 0) -> None:
        self._done.add(key)
        self.data["completed_keys"] = sorted(self._done)
        self.data.get("failed_keys", {}).pop(key, None)
        self.data["updated_at"] = _now_iso()
        self.data["stats"]["requests"] = client.total_requests
        self.data["stats"]["rate_limit_hits"] = client.rate_limit_hits
        self.data["stats"]["bars_saved"] = int(self.data["stats"].get("bars_saved", 0)) + bars_added
        self._flush()

    def mark_failed(self, key: str, err: str, client: TushareHttpClient) -> None:
        self.data.setdefault("failed_keys", {})[key] = f"{_now_iso()} {err[:200]}"
        self.data["updated_at"] = _now_iso()
        self.data["stats"]["requests"] = client.total_requests
        self.data["stats"]["rate_limit_hits"] = client.rate_limit_hits
        self._flush()

    def set_phase(self, phase: str) -> None:
        self.data["current_phase"] = phase
        self.data["updated_at"] = _now_iso()
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


def run_phase_1(
    client: TushareHttpClient,
    macro: MacroDataStore,
    store: MarketDataStore,
    state: SyncState,
    today_str: str,
) -> None:
    """Phase 1: CSI 300 & broad indices + Top 4 CSI 300 ETFs & 4 flagship ETFs (2012 ~ today)."""
    state.set_phase("phase1_csi300_etf_ratio")
    _log("=== Phase 1: CSI 300 & Broad Indices + Flagship ETFs (2012~today) ===")
    start_str = "20120101"

    for idx_code in EXTRA_BROAD_INDICES:
        k_basic = f"p1:index_dailybasic:{idx_code}"
        if not state.is_done(k_basic):
            try:
                rows = client.query_date_paginated(
                    "index_dailybasic",
                    {"ts_code": idx_code},
                    start_date=start_str,
                    end_date=today_str,
                    fields="ts_code,trade_date,total_mv,float_mv,total_share,float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb",
                    page_size_hint=2900,
                )
                cnt = macro.upsert_rows("index_dailybasic", idx_code, rows, unique_cols=["ts_code", "trade_date"])
                _log(f"  index_dailybasic {idx_code}: {cnt} rows cached")
                state.mark_done(k_basic, client)
            except Exception as exc:
                _log(f"  WARN index_dailybasic {idx_code}: {exc}")
                state.mark_failed(k_basic, str(exc), client)

        k_daily = f"p1:index_daily:{idx_code}"
        if not state.is_done(k_daily):
            try:
                rows = client.query_date_paginated(
                    "index_daily",
                    {"ts_code": idx_code},
                    start_date=start_str,
                    end_date=today_str,
                    page_size_hint=3900,
                )
                cnt = macro.upsert_rows("index_daily", idx_code, rows, unique_cols=["ts_code", "trade_date"])
                bars = tushare_daily_to_bars(idx_code, Market.CN, rows, is_cn_lot_vol=True)
                if bars:
                    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                _log(f"  index_daily {idx_code}: {cnt} rows cached (+{len(bars)} Cairn day bars)")
                state.mark_done(k_daily, client, bars_added=len(bars))
            except Exception as exc:
                _log(f"  WARN index_daily {idx_code}: {exc}")
                state.mark_failed(k_daily, str(exc), client)

    all_etfs = [e["ts_code"] for e in TOP_CSI300_ETFS] + EXTRA_FLAGSHIP_ETFS
    for etf_code in all_etfs:
        k_share = f"p1:fund_share:{etf_code}"
        if not state.is_done(k_share):
            try:
                rows = client.query_date_paginated(
                    "fund_share",
                    {"ts_code": etf_code},
                    start_date=start_str,
                    end_date=today_str,
                    page_size_hint=1900,
                )
                cnt = macro.upsert_rows("fund_share", etf_code, rows, unique_cols=["ts_code", "trade_date"])
                _log(f"  fund_share {etf_code}: {cnt} rows cached")
                state.mark_done(k_share, client)
            except Exception as exc:
                _log(f"  WARN fund_share {etf_code}: {exc}")
                state.mark_failed(k_share, str(exc), client)

        k_nav = f"p1:fund_nav:{etf_code}"
        if not state.is_done(k_nav):
            try:
                rows = client.query_date_paginated(
                    "fund_nav",
                    {"ts_code": etf_code},
                    date_field="nav_date",
                    start_date=start_str,
                    end_date=today_str,
                    page_size_hint=1900,
                )
                cnt = macro.upsert_rows(
                    "fund_nav",
                    etf_code,
                    rows,
                    unique_cols=["ts_code", "nav_date"],
                    sort_col="nav_date",
                )
                _log(f"  fund_nav {etf_code}: {cnt} rows cached")
                state.mark_done(k_nav, client)
            except Exception as exc:
                _log(f"  WARN fund_nav {etf_code}: {exc}")
                state.mark_failed(k_nav, str(exc), client)

        k_fd = f"p1:fund_daily:{etf_code}"
        if not state.is_done(k_fd):
            try:
                rows = client.query_date_paginated(
                    "fund_daily",
                    {"ts_code": etf_code},
                    start_date=start_str,
                    end_date=today_str,
                    page_size_hint=1900,
                )
                cnt = macro.upsert_rows("fund_daily", etf_code, rows, unique_cols=["ts_code", "trade_date"])
                bars = tushare_daily_to_bars(etf_code, Market.CN, rows, is_cn_lot_vol=True)
                if bars:
                    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                _log(f"  fund_daily {etf_code}: {cnt} rows cached (+{len(bars)} Cairn day bars)")
                state.mark_done(k_fd, client, bars_added=len(bars))
            except Exception as exc:
                _log(f"  WARN fund_daily {etf_code}: {exc}")
                state.mark_failed(k_fd, str(exc), client)


def run_phase_2(
    client: TushareHttpClient,
    macro: MacroDataStore,
    state: SyncState,
    today_str: str,
) -> None:
    """Phase 2: Macro market flows (moneyflow_hsgt & margin, 2015 ~ today)."""
    state.set_phase("phase2_macro_flows")
    _log("=== Phase 2: Macro Flows (moneyflow_hsgt + margin, 2015~today) ===")
    start_str = "20150101"

    k_hsgt = "p2:moneyflow_hsgt"
    if not state.is_done(k_hsgt):
        try:
            rows = client.query_date_paginated(
                "moneyflow_hsgt",
                {},
                start_date=start_str,
                end_date=today_str,
                page_size_hint=280,
            )
            cnt = macro.upsert_rows("flows", "moneyflow_hsgt", rows, unique_cols=["trade_date"])
            _log(f"  moneyflow_hsgt: {cnt} rows cached")
            state.mark_done(k_hsgt, client)
        except Exception as exc:
            _log(f"  WARN moneyflow_hsgt: {exc}")
            state.mark_failed(k_hsgt, str(exc), client)

    k_margin = "p2:margin"
    if not state.is_done(k_margin):
        try:
            rows = client.query_date_paginated(
                "margin",
                {},
                start_date=start_str,
                end_date=today_str,
                page_size_hint=3800,
            )
            cnt = macro.upsert_rows("flows", "margin", rows, unique_cols=["trade_date", "exchange_id"])
            _log(f"  margin: {cnt} rows cached")
            state.mark_done(k_margin, client)
        except Exception as exc:
            _log(f"  WARN margin: {exc}")
            state.mark_failed(k_margin, str(exc), client)


def run_phase_3(
    client: TushareHttpClient,
    macro: MacroDataStore,
    store: MarketDataStore,
    db: StateDatabase,
    state: SyncState,
    cn_symbols: list[str],
    start_str: str,
    today_str: str,
) -> None:
    """Phase 3: All CN universe symbols x 8y daily bars + adj_factor."""
    state.set_phase("phase3_cn_daily_8y")
    _log(f"=== Phase 3: CN Universe Daily Bars + Adj Factor ({len(cn_symbols)} symbols, {start_str}~{today_str}) ===")

    for idx, sym in enumerate(cn_symbols, start=1):
        kind = classify_cn_symbol(sym)
        k_day = f"p3:cn_day:{sym}"
        close_by_date: dict[str, float] = {}

        if not state.is_done(k_day):
            api_name = "index_daily" if kind == "index" else ("fund_daily" if kind == "etf" else "daily")
            try:
                rows = client.query_date_paginated(
                    api_name,
                    {"ts_code": sym},
                    start_date=start_str,
                    end_date=today_str,
                    page_size_hint=3900,
                )
                for r in rows:
                    if r.get("trade_date") and r.get("close") is not None:
                        close_by_date[str(r["trade_date"])] = float(r["close"])
                bars = tushare_daily_to_bars(sym, Market.CN, rows, is_cn_lot_vol=True)
                if bars:
                    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                if idx % 15 == 0 or idx == len(cn_symbols):
                    _log(f"  [CN day {idx}/{len(cn_symbols)}] {sym} ({api_name}): {len(bars)} bars")
                state.mark_done(k_day, client, bars_added=len(bars))
            except Exception as exc:
                _log(f"  WARN CN day {sym}: {exc}")
                state.mark_failed(k_day, str(exc), client)

        if kind == "stock":
            k_adj = f"p3:cn_adj:{sym}"
            if not state.is_done(k_adj):
                try:
                    adj_rows = client.query_date_paginated(
                        "adj_factor",
                        {"ts_code": sym},
                        start_date=start_str,
                        end_date=today_str,
                        page_size_hint=3900,
                    )
                    macro.upsert_rows("adj_factor", sym, adj_rows, unique_cols=["ts_code", "trade_date"])
                    # Synthesize corp_actions for Cairn dynamic forward adjustment if missing
                    if not close_by_date:
                        existing_bars = store.load_bars(sym, Period.DAY)
                        for b in existing_bars:
                            d_key = b.timestamp.astimezone().strftime("%Y%m%d")
                            close_by_date[d_key] = b.close
                    existing_ex = {a.ex_date for a in db.get_corp_actions(sym)}
                    synth = [
                        a
                        for a in adj_factors_to_corp_actions(sym, adj_rows, close_by_date)
                        if a.ex_date not in existing_ex
                    ]
                    if synth:
                        db.upsert_corp_actions(synth)
                    state.mark_done(k_adj, client)
                except Exception as exc:
                    _log(f"  WARN CN adj_factor {sym}: {exc}")
                    state.mark_failed(k_adj, str(exc), client)


def run_phase_4(
    client: TushareHttpClient,
    store: MarketDataStore,
    state: SyncState,
    hk_us_symbols: list[str],
    start_str: str,
    today_str: str,
) -> None:
    """Phase 4: All HK & US universe symbols x 8y daily bars."""
    state.set_phase("phase4_hk_us_daily_8y")
    _log(f"=== Phase 4: HK & US Universe Daily Bars ({len(hk_us_symbols)} symbols, {start_str}~{today_str}) ===")

    for idx, sym in enumerate(hk_us_symbols, start=1):
        k = f"p4:hkus_day:{sym}"
        if state.is_done(k):
            continue
        ts_code, market = cairn_to_tushare_code(sym)
        if ts_code is None:
            state.mark_done(k, client)
            continue
        api_name = "hk_daily" if market == Market.HK else "us_daily"
        try:
            rows = client.query_date_paginated(
                api_name,
                {"ts_code": ts_code},
                start_date=start_str,
                end_date=today_str,
                page_size_hint=3900,
            )
            bars = tushare_daily_to_bars(sym, market, rows, is_cn_lot_vol=False)
            if bars:
                store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
            if idx % 20 == 0 or idx == len(hk_us_symbols):
                _log(f"  [HK/US day {idx}/{len(hk_us_symbols)}] {sym} ({ts_code}): {len(bars)} bars")
            state.mark_done(k, client, bars_added=len(bars))
        except Exception as exc:
            _log(f"  WARN HK/US day {sym}: {exc}")
            state.mark_failed(k, str(exc), client)


def run_phase_5(
    client: TushareHttpClient,
    macro: MacroDataStore,
    state: SyncState,
    cn_stocks: list[str],
    start_str: str,
    today_str: str,
) -> None:
    """Phase 5: All CN universe stocks x 8y daily_basic valuation & MV factors."""
    state.set_phase("phase5_cn_daily_basic_8y")
    _log(f"=== Phase 5: CN Stocks daily_basic Factors ({len(cn_stocks)} stocks, {start_str}~{today_str}) ===")

    for idx, sym in enumerate(cn_stocks, start=1):
        k = f"p5:daily_basic:{sym}"
        if state.is_done(k):
            continue
        try:
            rows = client.query_date_paginated(
                "daily_basic",
                {"ts_code": sym},
                start_date=start_str,
                end_date=today_str,
                page_size_hint=3900,
            )
            cnt = macro.upsert_rows("daily_basic", sym, rows, unique_cols=["ts_code", "trade_date"])
            if idx % 20 == 0 or idx == len(cn_stocks):
                _log(f"  [daily_basic {idx}/{len(cn_stocks)}] {sym}: {cnt} rows")
            state.mark_done(k, client)
        except Exception as exc:
            _log(f"  WARN daily_basic {sym}: {exc}")
            state.mark_failed(k, str(exc), client)


def run_phase_6(
    client: TushareHttpClient,
    store: MarketDataStore,
    state: SyncState,
    cn_symbols: list[str],
    min_years: int,
) -> None:
    """Phase 6: CN 1m bars via stk_mins (8y chunked, resumable per 30-day window)."""
    state.set_phase("phase6_cn_1m_8y")
    # Prioritize ETFs first, then stocks (skip indices as stk_mins is for equities/ETFs)
    etfs = [s for s in cn_symbols if classify_cn_symbol(s) == "etf"]
    stocks = [s for s in cn_symbols if classify_cn_symbol(s) == "stock"]
    ordered = etfs + stocks

    end_d = date.today()
    start_d = date(end_d.year - min_years, end_d.month, 1)
    # Build 30-calendar-day windows (~21 trading days x 240 bars ≈ 5,040 rows < 8,000 cap)
    windows: list[tuple[date, date]] = []
    cur = end_d
    while cur >= start_d:
        win_start = max(start_d, cur - timedelta(days=29))
        windows.append((win_start, cur))
        cur = win_start - timedelta(days=1)

    _log(
        f"=== Phase 6: CN 1m Archive ({len(ordered)} symbols x {len(windows)} 30-day chunks, "
        f"{start_d.isoformat()}~{end_d.isoformat()}) ==="
    )

    for s_idx, sym in enumerate(ordered, start=1):
        sym_done_key = f"p6:1m_done:{sym}"
        if state.is_done(sym_done_key):
            continue

        empty_streak = 0
        sym_total_bars = 0
        for w_start, w_end in windows:
            ck = f"p6:1m:{sym}:{w_start.strftime('%Y%m%d')}_{w_end.strftime('%Y%m%d')}"
            if state.is_done(ck):
                continue
            try:
                rows = client.query(
                    "stk_mins",
                    {
                        "ts_code": sym,
                        "freq": "1min",
                        "start_date": f"{w_start.strftime('%Y-%m-%d')} 09:00:00",
                        "end_date": f"{w_end.strftime('%Y-%m-%d')} 15:30:00",
                    },
                )
                bars = tushare_mins_to_bars(sym, rows, period=Period.MIN_1)
                if bars:
                    store.save_bars(bars, session=TradeSessionFilter.INTRADAY)
                    sym_total_bars += len(bars)
                    empty_streak = 0
                else:
                    empty_streak += 1
                state.mark_done(ck, client, bars_added=len(bars))

                # 6 consecutive empty 30-day windows (~6 months empty) -> reached listing / data floor
                if empty_streak >= 6:
                    _log(f"  [1m {s_idx}/{len(ordered)}] {sym}: reached data floor before {w_start}, total +{sym_total_bars} bars")
                    break
            except Exception as exc:
                _log(f"  WARN 1m {sym} {w_start}~{w_end}: {exc}")
                state.mark_failed(ck, str(exc), client)
                # If API returns permission/not-supported error, stop this symbol
                if "权限" in str(exc) or "不存在" in str(exc):
                    break

        _log(f"  [1m {s_idx}/{len(ordered)}] {sym} finished (+{sym_total_bars} bars)")
        state.mark_done(sym_done_key, client)


def main() -> int:
    parser = argparse.ArgumentParser(description="Resumable Tushare archive sync for Cairn.")
    parser.add_argument("--phases", default="1,2,3,4,5,6", help="Comma-separated phases to execute (1..6)")
    parser.add_argument("--years", type=int, default=8, help="Daily history horizon in years (default: 8)")
    parser.add_argument("--min-years", type=int, default=8, help="Phase 6 1m history horizon in years (default: 8)")
    parser.add_argument("--interval", type=float, default=1.65, help="Min seconds between HTTP requests (default: 1.65)")
    parser.add_argument("--backoff", type=float, default=65.0, help="Seconds to wait on 429 rate limit (default: 65)")
    args = parser.parse_args()

    settings = load_settings()
    settings.ensure_dirs()
    token = settings.tushare_token.strip() or os.environ.get("TUSHARE_TOKEN", "").strip()
    http_url = settings.tushare_http_url.strip() or os.environ.get("TUSHARE_HTTP_URL", "").strip()
    if not token:
        _log("ERROR: TUSHARE_TOKEN not configured in ~/.cairn/.env or environment.")
        return 1

    db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, db)
    macro = MacroDataStore(settings.cairn_data_dir)
    state = SyncState(macro.root / "tushare_sync_state.json")

    client = TushareHttpClient(
        token=token,
        http_url=http_url,
        min_interval_seconds=args.interval,
        rate_limit_backoff_seconds=args.backoff,
        max_retries=6,
    )

    uni = load_universe(settings.universe_file)
    cn_symbols = [s for s, m, _, _ in uni.all_symbols() if m == Market.CN]
    hk_us_symbols = [s for s, m, _, _ in uni.all_symbols() if m in (Market.HK, Market.US)]
    cn_stocks = [s for s in cn_symbols if classify_cn_symbol(s) == "stock"]

    today_str = date.today().strftime("%Y%m%d")
    start_8y = date(date.today().year - args.years, 1, 1).strftime("%Y%m%d")
    phases = {p.strip() for p in args.phases.split(",") if p.strip()}

    _log(
        f"Starting Tushare archive sync | home={settings.cairn_home} | url={http_url} | "
        f"phases={sorted(phases)} | interval={args.interval}s | backoff={args.backoff}s"
    )
    t0 = time.monotonic()

    if "1" in phases:
        run_phase_1(client, macro, store, state, today_str)
    if "2" in phases:
        run_phase_2(client, macro, state, today_str)
    if "3" in phases:
        run_phase_3(client, macro, store, db, state, cn_symbols, start_8y, today_str)
    if "4" in phases:
        run_phase_4(client, store, state, hk_us_symbols, start_8y, today_str)
    if "5" in phases:
        run_phase_5(client, macro, state, cn_stocks, start_8y, today_str)
    if "6" in phases:
        run_phase_6(client, store, state, cn_symbols, min_years=args.min_years)

    state.set_phase("completed")
    elapsed = time.monotonic() - t0
    _log(
        f"All requested phases completed in {elapsed/60:.1f} min | "
        f"requests={client.total_requests} | rate_limit_hits={client.rate_limit_hits}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
