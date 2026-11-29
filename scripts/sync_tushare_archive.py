#!/usr/bin/env python3
"""Thin CLI wrapper around Cairn's unified `DataSyncService.run_tushare_archive()`.

Kept for direct script invocations and macOS `launchd` compatibility.
Equivalent unified CLI command:
  cairn sync --source tushare --phases 1,2,3,4,5,6 --interval 1.7 --backoff 65
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from cairn.core.config import load_settings
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.tushare import (
    MacroDataStore,
    TushareArchiveState as SyncState,
    is_window_covered_locally as _is_window_covered_locally,
)
from cairn.service.auth_service import AuthService
from cairn.service.data_sync_service import DataSyncService


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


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
    db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, db)
    macro = MacroDataStore(settings.cairn_data_dir)
    auth_svc = AuthService(settings=settings, state_db=db, store=store, env_path=settings.env_file_path)
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=db,
        store=store,
        macro_store=macro,
        universe_path=settings.universe_file,
    )

    if not sync_svc.is_tushare_configured:
        _log("ERROR: TUSHARE_TOKEN not configured in ~/.cairn/.env or environment.")
        return 1

    phases = {p.strip() for p in args.phases.split(",") if p.strip()}
    _log(
        f"Starting Tushare archive sync | home={settings.cairn_home} | url={sync_svc._effective_tushare_url()} | "
        f"phases={sorted(phases)} | interval={args.interval}s | backoff={args.backoff}s"
    )
    sync_svc.run_tushare_archive(
        phases=phases,
        years=args.years,
        min_years=args.min_years,
        interval=args.interval,
        backoff=args.backoff,
        log_cb=_log,
    )
    return 0


__all__ = ["SyncState", "_is_window_covered_locally", "main"]


if __name__ == "__main__":
    sys.exit(main())
