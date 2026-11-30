"""Free, zero-token US macro data refresher (FRED public CSV + Federal Reserve FOMC statements).

Design principles (Occam's Razor):
- Uses Cairn's existing `httpx` + `polars` stack (zero new dependencies).
- Persists FRED series (`DFF`, `T5YIFR`, `DTWEXAFEGS`, `VIXCLS`) under `~/.cairn/data/macro/macro/`
  as atomic Zstd Parquet (`US_FRED_<SERIES>.parquet`).
- Provides dual-source failover for core US Treasury yields (`US_TYCR`, `US_TRYCR`, `US_TBR`) by
  appending newer FRED dates (`DGS2`, `DGS10`, `DFII10`, `DTB4WK`, `DTB1YR`) without overwriting
  richer existing Tushare curve rows.
- Fetches official Federal Reserve FOMC monetary policy statements via RSS (live incremental) and
  canonical press release URLs (historical backfill), cached in `US_FOMC_STATEMENTS.parquet`.
"""

from __future__ import annotations

import csv
import html as html_lib
import io
import re
from datetime import datetime, timezone
from typing import Any
from xml.etree import ElementTree

import httpx

from cairn.data.tushare import MacroDataStore

FRED_CSV_BASE = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FED_MONETARY_RSS_URL = "https://www.federalreserve.gov/feeds/press_monetary.xml"

_DEFAULT_HEADERS = {
    "User-Agent": "CairnQuant/1.0 (https://github.com/cairn)",
    "Accept": "text/csv, text/xml, text/html, */*",
}

# Core free FRED series powering Gold & US Macro strategies
FRED_CORE_SERIES: tuple[str, ...] = (
    "DFF",         # Effective Federal Funds Rate (daily)
    "T5YIFR",      # 5-Year, 5-Year Forward Inflation Expectation Rate (daily)
    "DTWEXAFEGS",  # Trade Weighted US Dollar Index: Advanced Foreign Economies (daily)
    "VIXCLS",      # CBOE Volatility Index VIX (daily)
)

# Dual-source Treasury fallback series mapped to existing Cairn Tushare Parquet schemas
FRED_TREASURY_FALLBACK: dict[str, tuple[str, str]] = {
    # fred_id -> (cairn_macro_table, column_name)
    "DGS2": ("US_TYCR", "y2"),
    "DGS10": ("US_TYCR", "y10"),
    "DFII10": ("US_TRYCR", "y10"),
    "DTB4WK": ("US_TBR", "w4_ce"),
    "DTB1YR": ("US_TBR", "w52_ce"),
}

# Scheduled + emergency FOMC decision dates (2015-12 baseline through 2026-10)
HISTORICAL_FOMC_DATES: tuple[str, ...] = (
    "2015-12-16",
    "2016-01-27", "2016-03-16", "2016-04-27", "2016-06-15", "2016-07-27", "2016-09-21", "2016-11-02", "2016-12-14",
    "2017-02-01", "2017-03-15", "2017-05-03", "2017-06-14", "2017-07-26", "2017-09-20", "2017-11-01", "2017-12-13",
    "2018-01-31", "2018-03-21", "2018-05-02", "2018-06-13", "2018-08-01", "2018-09-26", "2018-11-08", "2018-12-19",
    "2019-01-30", "2019-03-20", "2019-05-01", "2019-06-19", "2019-07-31", "2019-09-18", "2019-10-30", "2019-12-11",
    "2020-01-29", "2020-03-15", "2020-04-29", "2020-06-10", "2020-07-29", "2020-09-16", "2020-11-05", "2020-12-16",
    "2021-01-27", "2021-03-17", "2021-04-28", "2021-06-16", "2021-07-28", "2021-09-22", "2021-11-03", "2021-12-15",
    "2022-01-26", "2022-03-16", "2022-05-04", "2022-06-15", "2022-07-27", "2022-09-21", "2022-11-02", "2022-12-14",
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14", "2023-07-26", "2023-09-20", "2023-11-01", "2023-12-13",
    "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12", "2024-07-31", "2024-09-18", "2024-11-07", "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28",
)


def parse_fred_csv(csv_text: str, *, min_date: str = "2014-01-01") -> list[dict[str, Any]]:
    """Parse FRED CSV text (`observation_date,VALUE`) into `[{"date": YYYYMMDD, "value": float}]`."""
    rows: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)  # skip header
    for parts in reader:
        if len(parts) < 2:
            continue
        raw_d = parts[0].strip()[:10]
        raw_v = parts[1].strip()
        if len(raw_d) != 10 or not raw_v or raw_v == ".":
            continue
        if raw_d < min_date:
            continue
        try:
            val = float(raw_v)
        except ValueError:
            continue
        rows.append({"date": raw_d.replace("-", ""), "value": val})
    return rows


def extract_fomc_statement_text(raw_html: str) -> str:
    """Extract clean prose paragraphs from an official federalreserve.gov monetary press release HTML."""
    m = re.search(r'<div id="article">([\s\S]*?)<div id="lastUpdate"', raw_html)
    if not m:
        m = re.search(r'<div id="article">([\s\S]*?)</div>\s*</div>\s*</div>', raw_html)
    if not m:
        m = re.search(r'<div id="leftText">([\s\S]*?)</div>', raw_html)
    body = m.group(1) if m else raw_html
    body = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", body, flags=re.IGNORECASE)
    paras = re.findall(r"<p[^>]*>([\s\S]*?)</p>", body, flags=re.IGNORECASE)
    cleaned: list[str] = []
    for p in paras:
        txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", p))
        txt = re.sub(r"\s+", " ", txt).strip()
        if len(txt) > 25 and not txt.lower().startswith(
            ("for release at", "share", "last update", "implementation note")
        ):
            cleaned.append(txt)
    if cleaned:
        return "\n\n".join(cleaned)[:5000]
    txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", body))
    return re.sub(r"\s+", " ", txt).strip()[:5000]


def parse_fed_monetary_rss(xml_text: str) -> list[tuple[str, str]]:
    """Parse `feeds/press_monetary.xml` returning `[(YYYY-MM-DD, url)]` for FOMC statements."""
    items: list[tuple[str, str]] = []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return items

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip().lower()
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        if "fomc statement" not in title and "federal reserve issues fomc statement" not in title:
            continue
        m = re.search(r"monetary(\d{8})[a-z]?\.htm", link)
        if not m:
            continue
        d8 = m.group(1)
        items.append((f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}", link))
    # Deduplicate by date keeping latest link
    dedup = {d: u for d, u in items}
    return sorted(dedup.items())


def refresh_us_macro_free(
    macro: MacroDataStore,
    *,
    series: tuple[str, ...] = FRED_CORE_SERIES,
    refresh_treasury_fallback: bool = True,
    min_date: str = "2014-01-01",
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Incrementally refresh free FRED macro series and dual-source US Treasury fallback curves.

    Never overwrites existing Tushare curve rows that carry full multi-tenor columns; only appends
    newer dates missing from `US_TYCR` / `US_TRYCR` / `US_TBR`.
    """
    summary: dict[str, Any] = {
        "updated": {},
        "treasury_fallback_added": {},
        "errors": {},
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }

    own_client = client is None
    http = client or httpx.Client(timeout=timeout, headers=_DEFAULT_HEADERS, follow_redirects=True)
    try:
        # 1. Core FRED tables (`US_FRED_<SERIES>.parquet`)
        for sid in series:
            table_name = f"US_FRED_{sid.upper()}"
            try:
                resp = http.get(FRED_CSV_BASE, params={"id": sid})
                resp.raise_for_status()
                parsed = parse_fred_csv(resp.text, min_date=min_date)
                existing = macro.read_table("macro", table_name)
                have_dates = (
                    set(existing["date"].cast(str).to_list())
                    if existing is not None and not existing.is_empty() and "date" in existing.columns
                    else set()
                )
                fresh = [r for r in parsed if r["date"] not in have_dates]
                if fresh:
                    macro.upsert_rows("macro", table_name, fresh, unique_cols=["date"], sort_col="date")
                summary["updated"][sid] = len(fresh)
            except Exception as exc:
                summary["errors"][sid] = str(exc)

        # 2. Dual-source US Treasury fallback (appends ONLY dates missing from local Tushare tables)
        if refresh_treasury_fallback:
            table_new_rows: dict[str, dict[str, dict[str, Any]]] = {}
            existing_dates_by_table: dict[str, set[str]] = {}
            for tbl in ("US_TYCR", "US_TRYCR", "US_TBR"):
                ex = macro.read_table("macro", tbl)
                if ex is not None and not ex.is_empty() and "date" in ex.columns:
                    existing_dates_by_table[tbl] = set(ex["date"].cast(str).to_list())
                else:
                    existing_dates_by_table[tbl] = set()

            for fred_id, (tbl, col_name) in FRED_TREASURY_FALLBACK.items():
                try:
                    resp = http.get(FRED_CSV_BASE, params={"id": fred_id})
                    resp.raise_for_status()
                    parsed = parse_fred_csv(resp.text, min_date=min_date)
                    have = existing_dates_by_table[tbl]
                    bucket = table_new_rows.setdefault(tbl, {})
                    for r in parsed:
                        d8 = r["date"]
                        if d8 in have:
                            continue
                        bucket.setdefault(d8, {"date": d8})[col_name] = r["value"]
                except Exception as exc:
                    summary["errors"][f"fallback_{fred_id}"] = str(exc)

            for tbl, by_d in table_new_rows.items():
                rows = [by_d[d] for d in sorted(by_d.keys())]
                if rows:
                    macro.upsert_rows("macro", tbl, rows, unique_cols=["date"], sort_col="date")
                summary["treasury_fallback_added"][tbl] = len(rows)
    finally:
        if own_client:
            http.close()

    return summary


def refresh_fomc_statements_free(
    macro: MacroDataStore,
    *,
    include_historical: bool = True,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Incrementally fetch official FOMC statements (Fed RSS + optional historical backfill).

    Cached in `~/.cairn/data/macro/macro/US_FOMC_STATEMENTS.parquet` so previously fetched
    statements are never re-downloaded.
    """
    existing = macro.read_table("macro", "US_FOMC_STATEMENTS")
    have_dates = (
        set(existing["date"].cast(str).to_list())
        if existing is not None and not existing.is_empty() and "date" in existing.columns
        else set()
    )

    candidate_urls: dict[str, list[str]] = {}
    if include_historical:
        for d_iso in HISTORICAL_FOMC_DATES:
            if d_iso not in have_dates:
                d8 = d_iso.replace("-", "")
                candidate_urls[d_iso] = [
                    f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{d8}a.htm",
                    f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{d8}b.htm",
                ]

    errors: dict[str, str] = {}
    own_client = client is None
    http = client or httpx.Client(timeout=timeout, headers=_DEFAULT_HEADERS, follow_redirects=True)
    fetched_rows: list[dict[str, Any]] = []
    try:
        # 1. Always probe live Fed monetary RSS for newly published FOMC statements
        try:
            rss_resp = http.get(FED_MONETARY_RSS_URL)
            if rss_resp.status_code == 200:
                for d_iso, url in parse_fed_monetary_rss(rss_resp.text):
                    if d_iso not in have_dates:
                        candidate_urls.setdefault(d_iso, [])
                        if url not in candidate_urls[d_iso]:
                            candidate_urls[d_iso].insert(0, url)
        except Exception as exc:
            errors["fed_rss"] = str(exc)

        # 2. Fetch missing statements
        for d_iso in sorted(candidate_urls.keys()):
            for url in candidate_urls[d_iso]:
                try:
                    r = http.get(url)
                    if r.status_code == 200 and len(r.text) > 1000:
                        txt = extract_fomc_statement_text(r.text)
                        low = txt.lower()
                        if len(txt) > 200 and (
                            "committee" in low or "federal reserve" in low or "target range" in low
                        ):
                            fetched_rows.append(
                                {
                                    "date": d_iso,
                                    "url": url,
                                    "text": txt,
                                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                                }
                            )
                            break
                except Exception as exc:
                    errors[d_iso] = str(exc)

        if fetched_rows:
            macro.upsert_rows(
                "macro",
                "US_FOMC_STATEMENTS",
                fetched_rows,
                unique_cols=["date"],
                sort_col="date",
            )
    finally:
        if own_client:
            http.close()

    total_after = len(have_dates) + len(fetched_rows)
    return {
        "added": len(fetched_rows),
        "total": total_after,
        "added_dates": [r["date"] for r in fetched_rows],
        "errors": errors,
    }
