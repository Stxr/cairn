"""Multi-market (CN / HK / US) security catalog syncer and online suggest fallback.

Longbridge OpenAPI's `security_list` only covers US overnight-eligible symbols and does not
expose full CN/HK/US stock directories or keyword search. This module fetches clean,
zero-auth public exchange/market directories into Cairn's local SQLite `symbol_catalog`
table so users can search by Chinese name (e.g. 工业富联, 中际旭创), English name/ticker
(e.g. AMD, Apple), pinyin initials, or stock code — with zero Longbridge quota consumption.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from cairn.core.config import load_universe
from cairn.data.quota import StateDatabase

DEFAULT_USER_AGENT = "CairnQuant/1.0 (https://github.com/cairn)"
EASTMONEY_CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
EASTMONEY_SUGGEST_URL = "https://searchapi.eastmoney.com/api/suggest/get"
EASTMONEY_SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"

# Core well-known indices that Longbridge supports cleanly
BUILTIN_CORE_INDICES: list[dict[str, str]] = [
    {"symbol": "000001.SH", "code": "000001", "market": "CN", "name_zh": "上证指数", "name_en": "SSE Composite Index", "pinyin": "SZZS", "asset_type": "INDEX"},
    {"symbol": "399001.SZ", "code": "399001", "market": "CN", "name_zh": "深证成指", "name_en": "SZSE Component Index", "pinyin": "SZCZ", "asset_type": "INDEX"},
    {"symbol": "399006.SZ", "code": "399006", "market": "CN", "name_zh": "创业板指", "name_en": "ChiNext Index", "pinyin": "CYBZ", "asset_type": "INDEX"},
    {"symbol": "000300.SH", "code": "000300", "market": "CN", "name_zh": "沪深300", "name_en": "CSI 300 Index", "pinyin": "HS300", "asset_type": "INDEX"},
    {"symbol": "000905.SH", "code": "000905", "market": "CN", "name_zh": "中证500", "name_en": "CSI 500 Index", "pinyin": "ZZ500", "asset_type": "INDEX"},
    {"symbol": "000688.SH", "code": "000688", "market": "CN", "name_zh": "科创50", "name_en": "STAR 50 Index", "pinyin": "KC50", "asset_type": "INDEX"},
    {"symbol": "HSI.HK", "code": "HSI", "market": "HK", "name_zh": "恒生指数", "name_en": "Hang Seng Index", "pinyin": "HSZS", "asset_type": "INDEX"},
    {"symbol": "HSTECH.HK", "code": "HSTECH", "market": "HK", "name_zh": "恒生科技指数", "name_en": "Hang Seng Tech Index", "pinyin": "HSKJZS", "asset_type": "INDEX"},
    {"symbol": "HSCEI.HK", "code": "HSCEI", "market": "HK", "name_zh": "恒生国企指数", "name_en": "Hang Seng China Enterprises", "pinyin": "HSGQZS", "asset_type": "INDEX"},
]


@dataclass
class CatalogSyncResult:
    total_upserted: int
    total_catalog_size: int
    by_market: dict[str, int]
    warnings: list[str] = field(default_factory=list)


def normalize_hk_code(raw_code: str) -> str:
    """Normalize HK code to Longbridge format (strip leading zeros on numeric codes: 00700 -> 700)."""
    c = raw_code.strip().upper()
    if c.isdigit():
        return c.lstrip("0") or "0"
    return c


def normalize_cn_symbol(raw_code: str, mkt_num: int | str) -> tuple[str, str] | None:
    """Normalize CN 6-digit code + Eastmoney mkt_num (1=SH, 0=SZ) to Longbridge symbol."""
    code = raw_code.strip().upper()
    if len(code) != 6 or not code.isdigit():
        return None
    mkt = str(mkt_num).strip()
    if mkt == "1":
        return f"{code}.SH", code
    if mkt == "0":
        return f"{code}.SZ", code
    return None


def normalize_us_symbol(raw_code: str) -> tuple[str, str] | None:
    """Normalize US ticker to Longbridge format (e.g. BRK/B -> BRK.B.US)."""
    code = raw_code.strip().upper().replace("/", ".")
    if not code or len(code) > 12:
        return None
    # Skip malformed symbols containing spaces or non-ticker punctuation
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for ch in code):
        return None
    if code.startswith(".") or code.endswith("."):
        return None
    return f"{code}.US", code


def _looks_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


async def _fetch_eastmoney_clist(
    client: httpx.AsyncClient,
    *,
    fs: str,
    page_size: int = 100,
    max_pages: int = 200,
    concurrency: int = 6,
) -> list[dict[str, Any]]:
    """Fetch all pages of an Eastmoney clist query with bounded concurrency."""
    base_params = {
        "pz": page_size,
        "po": 1,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "fid": "f12",
        "fs": fs,
        "fields": "f12,f13,f14",
    }

    async def _get_page(pn: int) -> tuple[int, list[dict[str, Any]]]:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = await client.get(EASTMONEY_CLIST_URL, params={**base_params, "pn": pn})
                resp.raise_for_status()
                data = resp.json().get("data") or {}
                total = int(data.get("total") or 0)
                diff = data.get("diff") or []
                if isinstance(diff, dict):
                    diff = list(diff.values())
                return total, list(diff)
            except Exception as exc:
                last_err = exc
                await asyncio.sleep(0.4 * (attempt + 1))
        if last_err is not None:
            raise last_err
        return 0, []

    total, first_rows = await _get_page(1)
    if not first_rows:
        return []
    actual_page_size = max(len(first_rows), 1)
    total_pages = min(max_pages, (total + actual_page_size - 1) // actual_page_size)
    if total_pages <= 1:
        return first_rows

    sem = asyncio.Semaphore(concurrency)

    async def _bounded_page(pn: int) -> list[dict[str, Any]]:
        async with sem:
            _, rows = await _get_page(pn)
            return rows

    rest = await asyncio.gather(*(_bounded_page(pn) for pn in range(2, total_pages + 1)))
    out = list(first_rows)
    for chunk in rest:
        out.extend(chunk)
    return out


async def fetch_cn_catalog(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Fetch CN A-shares, ETFs, and core 6-digit indices from Eastmoney."""
    entries: dict[str, dict[str, Any]] = {}
    groups = [
        ("STOCK", "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"),
        ("ETF", "b:MK0021,b:MK0022,b:MK0023,b:MK0024"),
        ("INDEX", "m:1+s:2,m:0+t:5"),
    ]
    for asset_type, fs in groups:
        rows = await _fetch_eastmoney_clist(client, fs=fs)
        for r in rows:
            norm = normalize_cn_symbol(str(r.get("f12") or ""), r.get("f13", ""))
            if not norm:
                continue
            sym, code = norm
            name = str(r.get("f14") or "").strip()
            if not name:
                continue
            # Prefer STOCK/ETF over INDEX if same code ever collides
            if sym in entries and asset_type == "INDEX":
                continue
            entries[sym] = {
                "symbol": sym,
                "code": code,
                "market": "CN",
                "name_zh": name,
                "name_en": "",
                "pinyin": "",
                "asset_type": asset_type,
                "source": "eastmoney",
            }
    return list(entries.values())


async def fetch_hk_catalog(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Fetch HK equities & ETFs from Eastmoney, normalized to Longbridge `.HK` codes."""
    entries: dict[str, dict[str, Any]] = {}
    rows = await _fetch_eastmoney_clist(client, fs="m:116+t:3,m:116+t:4,m:116+t:1,m:116+t:2")
    for r in rows:
        raw_code = str(r.get("f12") or "").strip().upper()
        name = str(r.get("f14") or "").strip()
        if not raw_code or not name:
            continue
        code = normalize_hk_code(raw_code)
        sym = f"{code}.HK"
        asset_type = "ETF" if "ETF" in name.upper() else "STOCK"
        entries[sym] = {
            "symbol": sym,
            "code": code,
            "market": "HK",
            "name_zh": name if _looks_cjk(name) else "",
            "name_en": "" if _looks_cjk(name) else name,
            "pinyin": "",
            "asset_type": asset_type,
            "source": "eastmoney",
        }
    return list(entries.values())


def _parse_nasdaq_pipe_file(text: str, *, is_nasdaq: bool) -> list[dict[str, Any]]:
    """Parse official NASDAQ Trader nasdaqlisted.txt / otherlisted.txt pipe-delimited files."""
    lines = text.splitlines()
    if len(lines) < 2:
        return []
    header = [h.strip() for h in lines[0].split("|")]
    idx = {name: i for i, name in enumerate(header)}
    sym_col = idx.get("Symbol" if is_nasdaq else "ACT Symbol", 0)
    name_col = idx.get("Security Name", 1)
    test_col = idx.get("Test Issue", -1)
    etf_col = idx.get("ETF", -1)

    out: list[dict[str, Any]] = []
    for line in lines[1:]:
        if not line or line.startswith("File Creation Time"):
            continue
        cols = line.split("|")
        if len(cols) <= max(sym_col, name_col):
            continue
        if test_col >= 0 and len(cols) > test_col and cols[test_col].strip().upper() == "Y":
            continue
        raw_sym = cols[sym_col].strip()
        if "$" in raw_sym:
            # Skip preferred/warrant suffixes using $ in ACT symbol notation
            continue
        norm = normalize_us_symbol(raw_sym)
        if not norm:
            continue
        sym, code = norm
        sec_name = cols[name_col].strip()
        # Trim verbose suffixes like " - Common Stock" for cleaner display
        clean_name = sec_name.split(" - ")[0].strip() if " - " in sec_name else sec_name
        is_etf = etf_col >= 0 and len(cols) > etf_col and cols[etf_col].strip().upper() == "Y"
        out.append(
            {
                "symbol": sym,
                "code": code,
                "market": "US",
                "name_zh": "",
                "name_en": clean_name or sec_name,
                "pinyin": "",
                "asset_type": "ETF" if is_etf else "STOCK",
                "source": "nasdaqtrader",
            }
        )
    return out


async def fetch_us_catalog(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch US stocks/ETFs from official NASDAQ Trader directory and enrich Chinese names from Eastmoney."""
    entries: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    # 1) Official NASDAQ Trader pipe files (all NASDAQ + NYSE + AMEX stocks & ETFs)
    for url, is_nasdaq in ((NASDAQ_LISTED_URL, True), (OTHER_LISTED_URL, False)):
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            for item in _parse_nasdaq_pipe_file(resp.text, is_nasdaq=is_nasdaq):
                entries[item["symbol"]] = item
        except Exception as exc:
            warnings.append(f"NASDAQ Trader ({url.rsplit('/', 1)[-1]}) 拉取失败: {exc}")

    # 2) Enrich with Eastmoney US Chinese names (e.g. AMD -> 超威半导体, NVDA -> 英伟达)
    try:
        em_rows = await _fetch_eastmoney_clist(client, fs="m:105,m:106,m:107")
        for r in em_rows:
            norm = normalize_us_symbol(str(r.get("f12") or ""))
            if not norm:
                continue
            sym, code = norm
            raw_name = str(r.get("f14") or "").strip()
            if not raw_name:
                continue
            is_zh = _looks_cjk(raw_name)
            existing = entries.get(sym)
            if existing is not None:
                if is_zh:
                    existing["name_zh"] = raw_name
                elif not existing["name_en"]:
                    existing["name_en"] = raw_name
            else:
                entries[sym] = {
                    "symbol": sym,
                    "code": code,
                    "market": "US",
                    "name_zh": raw_name if is_zh else "",
                    "name_en": "" if is_zh else raw_name,
                    "pinyin": "",
                    "asset_type": "ETF" if "ETF" in raw_name.upper() else "STOCK",
                    "source": "eastmoney",
                }
    except Exception as exc:
        warnings.append(f"Eastmoney 美股中文名补充失败: {exc}")

    return list(entries.values()), warnings


def _map_suggest_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert one Eastmoney suggest item into a normalized Longbridge CN/HK/US entry."""
    mkt_num = str(row.get("MktNum") or "").strip()
    classify = str(row.get("Classify") or "").strip()
    raw_code = str(row.get("Code") or "").strip().upper()
    name = str(row.get("Name") or "").strip()
    pinyin = str(row.get("PinYin") or "").strip().upper()
    if not raw_code or not name:
        return None

    # Ignore unsupported markets (NEEQ / TWSE / futures / bonds)
    if classify in ("NEEQ", "TWSE", "Future", "Bond", "Option"):
        return None

    if mkt_num in ("1", "0"):
        norm = normalize_cn_symbol(raw_code, mkt_num)
        if not norm:
            return None
        sym, code = norm
        asset_type = "INDEX" if classify == "Index" else "ETF" if classify in ("Fund", "ETF") else "STOCK"
        return {
            "symbol": sym,
            "code": code,
            "market": "CN",
            "name_zh": name,
            "name_en": "",
            "pinyin": pinyin,
            "asset_type": asset_type,
            "source": "eastmoney_suggest",
        }
    if mkt_num == "116" or classify == "HK":
        code = normalize_hk_code(raw_code)
        return {
            "symbol": f"{code}.HK",
            "code": code,
            "market": "HK",
            "name_zh": name if _looks_cjk(name) else "",
            "name_en": "" if _looks_cjk(name) else name,
            "pinyin": pinyin,
            "asset_type": "ETF" if "ETF" in name.upper() else "STOCK",
            "source": "eastmoney_suggest",
        }
    if mkt_num in ("105", "106", "107") or classify == "UsStock":
        norm = normalize_us_symbol(raw_code)
        if not norm:
            return None
        sym, code = norm
        is_zh = _looks_cjk(name)
        return {
            "symbol": sym,
            "code": code,
            "market": "US",
            "name_zh": name if is_zh else "",
            "name_en": "" if is_zh else name,
            "pinyin": pinyin,
            "asset_type": "ETF" if "ETF" in name.upper() else "STOCK",
            "source": "eastmoney_suggest",
        }
    return None


async def suggest_symbols_online(
    query: str,
    *,
    market: str | None = None,
    limit: int = 12,
    timeout: float = 2.5,
) -> list[dict[str, Any]]:
    """Best-effort live autocomplete fallback (zero auth) for newly listed or uncached symbols."""
    q = query.strip()
    if not q:
        return []
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_USER_AGENT},
        ) as client:
            resp = await client.get(
                EASTMONEY_SUGGEST_URL,
                params={
                    "input": q,
                    "type": 14,
                    "token": EASTMONEY_SUGGEST_TOKEN,
                    "count": max(limit * 2, 15),
                },
            )
            resp.raise_for_status()
            rows = (resp.json().get("QuotationCodeTable") or {}).get("Data") or []
    except Exception:
        return []

    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    target_mkt = market.upper() if market and market.upper() in ("CN", "HK", "US") else None
    for row in rows:
        mapped = _map_suggest_row(row)
        if not mapped:
            continue
        if target_mkt and mapped["market"] != target_mkt:
            continue
        if mapped["symbol"] in seen:
            continue
        seen.add(mapped["symbol"])
        results.append(mapped)
        if len(results) >= limit:
            break
    return results


async def sync_symbol_catalog(
    state_db: StateDatabase,
    *,
    markets: tuple[str, ...] = ("CN", "HK", "US"),
    universe_path: Path | None = None,
    timeout: float = 20.0,
) -> CatalogSyncResult:
    """Fetch full CN/HK/US security directories and persist them into SQLite `symbol_catalog`."""
    norm_markets = tuple(m.strip().upper() for m in markets if m.strip().upper() in ("CN", "HK", "US"))
    if not norm_markets:
        norm_markets = ("CN", "HK", "US")

    all_entries: list[dict[str, Any]] = []
    warnings: list[str] = []

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_USER_AGENT},
    ) as client:
        if "CN" in norm_markets:
            try:
                all_entries.extend(await fetch_cn_catalog(client))
            except Exception as exc:
                warnings.append(f"CN 目录同步失败: {exc}")
        if "HK" in norm_markets:
            try:
                all_entries.extend(await fetch_hk_catalog(client))
            except Exception as exc:
                warnings.append(f"HK 目录同步失败: {exc}")
        if "US" in norm_markets:
            us_entries, us_warns = await fetch_us_catalog(client)
            all_entries.extend(us_entries)
            warnings.extend(us_warns)

    # Always merge built-in core indices
    for idx_row in BUILTIN_CORE_INDICES:
        if idx_row["market"] in norm_markets:
            all_entries.append({**idx_row, "source": "builtin"})

    # Merge existing security_static & universe.yaml so user-configured names always stay present
    for st in state_db.list_all_statics():
        all_entries.append(
            {
                "symbol": st.symbol.upper(),
                "code": st.symbol.upper().split(".", 1)[0],
                "market": st.market.value,
                "name_zh": st.name_zh,
                "name_en": st.name_en,
                "pinyin": "",
                "asset_type": "STOCK",
                "source": "security_static",
            }
        )

    if universe_path is not None and universe_path.exists():
        try:
            uni = load_universe(universe_path)
            for mkt, grp in uni.markets.items():
                for entry in grp.symbols:
                    sym = entry.symbol.upper()
                    is_zh = _looks_cjk(entry.name)
                    all_entries.append(
                        {
                            "symbol": sym,
                            "code": sym.split(".", 1)[0],
                            "market": mkt.value,
                            "name_zh": entry.name if is_zh else "",
                            "name_en": "" if is_zh else entry.name,
                            "pinyin": "",
                            "asset_type": "STOCK",
                            "source": "universe",
                        }
                    )
        except Exception as exc:
            warnings.append(f"读取 universe.yaml 跳过: {exc}")

    upserted = state_db.upsert_catalog_entries(all_entries)
    stats = state_db.get_catalog_stats()
    return CatalogSyncResult(
        total_upserted=upserted,
        total_catalog_size=int(stats["total"]),
        by_market=dict(stats["by_market"]),
        warnings=warnings,
    )
