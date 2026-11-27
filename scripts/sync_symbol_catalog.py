#!/usr/bin/env python3
"""Standalone stable script to sync CN / HK / US security directory into Cairn's local SQLite cache.

Usage:
    uv run python scripts/sync_symbol_catalog.py
    uv run python scripts/sync_symbol_catalog.py --markets CN,HK,US
    uv run python scripts/sync_symbol_catalog.py --search 工业富联

Equivalent CLI command for installed users:
    cairn catalog sync
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from cairn.core.config import load_settings
from cairn.data.catalog import sync_symbol_catalog
from cairn.data.quota import StateDatabase


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync CN / HK / US stock & ETF catalog into Cairn's local SQLite database (zero Longbridge quota)."
    )
    parser.add_argument(
        "--markets",
        default="CN,HK,US",
        help="Comma-separated markets to sync (default: CN,HK,US)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override SQLite path (default: <CAIRN_DATA_DIR>/cairn_state.sqlite)",
    )
    parser.add_argument(
        "--search",
        default="",
        help="Optional verification query to run after syncing (e.g. 工业富联 / 中际旭创 / AMD)",
    )
    args = parser.parse_args()

    settings = load_settings()
    settings.ensure_dirs()
    db_path = args.db.expanduser().resolve() if args.db else (settings.cairn_data_dir / "cairn_state.sqlite")
    state_db = StateDatabase(db_path)

    markets = tuple(m.strip().upper() for m in args.markets.split(",") if m.strip())
    print(f"[cairn] Syncing symbol catalog ({', '.join(markets)}) -> {db_path} ...")
    res = asyncio.run(
        sync_symbol_catalog(
            state_db,
            markets=markets,
            universe_path=settings.universe_file,
        )
    )
    print(
        f"[cairn] Done! Upserted {res.total_upserted:,} rows; "
        f"local catalog total: {res.total_catalog_size:,} ({res.by_market})"
    )
    for w in res.warnings:
        print(f"[cairn] Warning: {w}")

    if args.search.strip():
        hits = state_db.search_symbol_catalog(args.search.strip(), limit=10)
        print(f"\nSearch '{args.search.strip()}' ({len(hits)} hits):")
        for h in hits:
            print(f"  {h['symbol']:<12} {h['market']:<3} {h['name']}  ({h['asset_type']})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
