"""Free, zero-token public Chinese macro data refresher (Eastmoney + CSIndex + SSE).

Keeps `~/.cairn/data/macro/` up-to-date even when Tushare is disabled or expired,
strictly matching Cairn's existing Parquet schemas (`CN10Y`, `000300.SH` `index_dailybasic`,
Top-4 CSI 300 ETF `fund_share` / `fund_nav`, `CN_M`, `CN_CPI`, `CN_PPI`) without creating
parallel tables.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from cairn.data.tushare import TOP_CSI300_ETFS, MacroDataStore

EASTMONEY_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EASTMONEY_PUSH2_URL = "https://push2.eastmoney.com/api/qt/stock/get"
EASTMONEY_FUND_LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz"
SSE_COMMON_QUERY_URL = "https://query.sse.com.cn/commonQuery.do"
CSINDEX_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"

_TZ_SH = ZoneInfo("Asia/Shanghai")

_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
}


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _date_str_to_yyyymmdd(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[:4]}{s[5:7]}{s[8:10]}"
    if len(s) == 8 and s.isdigit():
        return s
    return None


def _date_str_to_yyyymm(raw: Any) -> str | None:
    d8 = _date_str_to_yyyymmdd(raw)
    return d8[:6] if d8 else None


def parse_eastmoney_cn10y(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        d8 = _date_str_to_yyyymmdd(r.get("SOLAR_DATE"))
        y = _to_float(r.get("EMM00166466"))
        if d8 and y is not None and y > 0:
            out.append({"trade_date": d8, "curve_term": "10.0000", "yield": f"{y:.6f}"})
    return out


def parse_csindex_csi300_pe(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        d8 = _date_str_to_yyyymmdd(r.get("tradeDate"))
        pe = _to_float(r.get("peg"))
        if d8 and pe is not None and pe > 0:
            out.append(
                {
                    "ts_code": "000300.SH",
                    "trade_date": d8,
                    "pe": pe,
                    "pe_ttm": pe,
                }
            )
    return out


def parse_eastmoney_cn_m(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        ym = _date_str_to_yyyymm(r.get("REPORT_DATE"))
        m1_yoy = _to_float(r.get("CURRENCY_SAME"))
        if ym and m1_yoy is not None:
            out.append(
                {
                    "month": ym,
                    "m1": _to_float(r.get("CURRENCY")),
                    "m1_yoy": m1_yoy,
                    "m2": _to_float(r.get("BASIC_CURRENCY")),
                    "m2_yoy": _to_float(r.get("BASIC_CURRENCY_SAME")),
                }
            )
    return out


def parse_eastmoney_cpi(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        ym = _date_str_to_yyyymm(r.get("REPORT_DATE"))
        yoy = _to_float(r.get("NATIONAL_SAME"))
        if ym and yoy is not None:
            out.append(
                {
                    "month": ym,
                    "nt_val": _to_float(r.get("NATIONAL_BASE")),
                    "nt_yoy": yoy,
                }
            )
    return out


def parse_eastmoney_ppi(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        ym = _date_str_to_yyyymm(r.get("REPORT_DATE"))
        yoy = _to_float(r.get("BASE_SAME"))
        if ym and yoy is not None:
            out.append(
                {
                    "month": ym,
                    "ppi_yoy": yoy,
                }
            )
    return out


def _prev_weekday(d: date) -> date:
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def _ts_code_to_eastmoney_secid(ts_code: str) -> str:
    code, _, suffix = ts_code.upper().strip().partition(".")
    prefix = "1" if suffix == "SH" else "0"
    return f"{prefix}.{code}"


def parse_eastmoney_push2_index_mv(
    body: dict[str, Any] | None,
    *,
    ts_code: str = "000300.SH",
    require_post_close: bool = True,
) -> dict[str, Any] | None:
    """Parse Eastmoney `push2` `stock/get` snapshot for index float/total market cap.

    Uses the exact quote timestamp (`f86`, Asia/Shanghai) so weekends/holidays never produce
    bogus dates. When `require_post_close=True`, skips mid-session intraday snapshots (`< 15:00` CST)
    for today so closing market cap is never polluted by an open-market value.
    """
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return None
    f86 = _to_float(data.get("f86"))
    float_mv = _to_float(data.get("f117"))
    total_mv = _to_float(data.get("f116"))
    if f86 is None or f86 <= 0 or float_mv is None or float_mv <= 0:
        return None
    quote_dt = datetime.fromtimestamp(f86, tz=_TZ_SH)
    if require_post_close and quote_dt.date() == datetime.now(_TZ_SH).date() and quote_dt.hour < 15:
        return None
    out: dict[str, Any] = {
        "ts_code": ts_code.upper().strip(),
        "trade_date": quote_dt.strftime("%Y%m%d"),
        "float_mv": float_mv,
    }
    # Note: Eastmoney push2 `f117`/`f85` match Tushare `float_mv`/`float_share` within ~0.04%,
    # whereas `f116` omits non-A total shares vs Tushare `total_mv` — leave `total_mv` for Tushare.
    float_share = _to_float(data.get("f85"))
    if float_share is not None and float_share > 0:
        out["float_share"] = float_share
    return out


def parse_sse_etf_shares(
    rows: list[dict[str, Any]],
    target_codes: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Parse SSE `COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L` rows into `fund_share` schema (`fd_share` in 万份)."""
    by_ts: dict[str, list[dict[str, Any]]] = {}
    clean_targets = {c.split(".")[0].strip() for c in target_codes}
    for r in rows:
        if not isinstance(r, dict):
            continue
        sec_code = str(r.get("SEC_CODE") or "").strip()
        if not sec_code or sec_code not in clean_targets:
            continue
        d8 = _date_str_to_yyyymmdd(r.get("STAT_DATE"))
        vol_wan = _to_float(r.get("TOT_VOL"))
        if not d8 or vol_wan is None or vol_wan <= 0:
            continue
        ts_code = f"{sec_code}.SH"
        by_ts.setdefault(ts_code, []).append(
            {
                "ts_code": ts_code,
                "trade_date": d8,
                "fd_share": vol_wan,
                "fund_type": "ETF",
                "market": "SH",
            }
        )
    return by_ts


def parse_eastmoney_push2_etf_share(
    body: dict[str, Any] | None,
    *,
    ts_code: str,
    share_date: str | None = None,
) -> dict[str, Any] | None:
    """Parse Eastmoney `push2` `f84` (total shares in 份) into Tushare `fund_share` schema (万份).

    Note: Eastmoney `push2` `f84` on trading day T reflects exchange-published settlement shares
    as of T-1 (verified identical to SSE `STAT_DATE = T-1`). When `share_date` is omitted, derives
    T-1 weekday from `f86`.
    """
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return None
    shares_raw = _to_float(data.get("f84")) or _to_float(data.get("f85"))
    if shares_raw is None or shares_raw <= 0:
        return None
    d8 = _date_str_to_yyyymmdd(share_date) if share_date else None
    if not d8:
        f86 = _to_float(data.get("f86"))
        if f86 is None or f86 <= 0:
            return None
        q_date = datetime.fromtimestamp(f86, tz=_TZ_SH).date()
        d8 = _prev_weekday(q_date).strftime("%Y%m%d")
    clean_ts = ts_code.upper().strip()
    _, _, mkt = clean_ts.partition(".")
    return {
        "ts_code": clean_ts,
        "trade_date": d8,
        "fd_share": round(shares_raw / 1e4, 4),
        "fund_type": "ETF",
        "market": mkt or "SZ",
    }


def parse_eastmoney_fund_lsjz(
    body: dict[str, Any] | None,
    *,
    ts_code: str,
) -> list[dict[str, Any]]:
    """Parse Eastmoney Tiantian Fund `f10/lsjz` historical daily NAV into `fund_nav` schema."""
    data = body.get("Data") if isinstance(body, dict) else None
    items = data.get("LSJZList") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    clean_ts = ts_code.upper().strip()
    out: list[dict[str, Any]] = []
    for r in items:
        if not isinstance(r, dict):
            continue
        d8 = _date_str_to_yyyymmdd(r.get("FSRQ"))
        unit_nav = _to_float(r.get("DWJZ"))
        accum_nav = _to_float(r.get("LJJZ"))
        if not d8 or unit_nav is None or unit_nav <= 0:
            continue
        row: dict[str, Any] = {
            "ts_code": clean_ts,
            "nav_date": d8,
            "unit_nav": unit_nav,
        }
        if accum_nav is not None and accum_nav > 0:
            row["accum_nav"] = accum_nav
        out.append(row)
    return out


def refresh_csi300_etf_ratio_free(
    macro: MacroDataStore,
    *,
    lookback_days: int = 10,
    timeout: float = 12.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Zero-token refresher for CSI 300 float_mv + Top-4 CSI 300 ETF `fund_share` & `fund_nav`.

    Sources:
    - `000300.SH` post-close `float_mv` / `total_mv`: Eastmoney `push2` (`1.000300`, `f117`/`f116`).
      Enriches existing PE-only rows without losing `pe_ttm`, and skips dates that already carry `float_mv`.
    - SH ETFs (`510300.SH`, `510310.SH`, `510330.SH`) daily `fund_share`: SSE official `query.sse.com.cn`
      (supports recent historical lookback) with Eastmoney `push2` fallback.
    - SZ ETF (`159919.SZ`) daily `fund_share`: Eastmoney `push2` (`0.159919`, `f84`), date-aligned to SSE
      confirmed settlement date (`T-1`).
    - All 4 ETFs daily `fund_nav`: Eastmoney Tiantian Fund `f10/lsjz` (full historical daily NAV).
    """
    summary: dict[str, Any] = {"updated": {}, "errors": {}}
    own_client = client is None
    http = client or httpx.Client(timeout=timeout, headers=_DEFAULT_HEADERS, follow_redirects=True)
    today_cn = datetime.now(_TZ_SH).date()

    def _get_json_retry(url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None, attempts: int = 2) -> Any:
        last_exc: Exception | None = None
        for idx in range(attempts):
            try:
                req_headers = dict(headers) if headers else {}
                if idx > 0:
                    req_headers["Connection"] = "close"
                r = http.get(url, params=params, headers=req_headers or None)
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    try:
        # 1) CSI 300 post-close float_mv from Eastmoney push2
        try:
            body_mv = _get_json_retry(
                EASTMONEY_PUSH2_URL,
                params={"secid": "1.000300", "fields": "f43,f57,f58,f84,f85,f86,f116,f117"},
            )
            mv_row = parse_eastmoney_push2_index_mv(body_mv, ts_code="000300.SH", require_post_close=True)
            added_mv = 0
            if mv_row is not None:
                td = mv_row["trade_date"]
                existing_idx = macro.read_table("index_dailybasic", "000300.SH")
                already_has_mv = False
                existing_pe_row: dict[str, Any] | None = None
                if existing_idx is not None and not existing_idx.is_empty():
                    for r in existing_idx.iter_rows(named=True):
                        if str(r.get("trade_date") or "")[:8] == td:
                            if r.get("float_mv") is not None and float(r["float_mv"]) > 0:
                                already_has_mv = True
                            else:
                                existing_pe_row = dict(r)
                            break
                if not already_has_mv:
                    merged_row = {**(existing_pe_row or {}), **mv_row}
                    macro.upsert_rows(
                        "index_dailybasic",
                        "000300.SH",
                        [merged_row],
                        unique_cols=["ts_code", "trade_date"],
                        sort_col="trade_date",
                    )
                    added_mv = 1
            summary["updated"]["CSI300_FLOAT_MV"] = added_mv
        except Exception as exc:
            summary["errors"]["CSI300_FLOAT_MV"] = str(exc)

        # 2) SH ETFs daily `fund_share` from SSE official endpoint (also confirms latest exchange STAT_DATE)
        sh_etfs = [e["ts_code"] for e in TOP_CSI300_ETFS if e["ts_code"].endswith(".SH")]
        sz_etfs = [e["ts_code"] for e in TOP_CSI300_ETFS if e["ts_code"].endswith(".SZ")]
        sh_existing_dates: dict[str, set[str]] = {}
        for code in sh_etfs:
            df = macro.read_table("fund_share", code)
            sh_existing_dates[code] = (
                set(df["trade_date"].cast(str).to_list())
                if df is not None and not df.is_empty() and "trade_date" in df.columns
                else set()
            )

        sse_latest_stat_date: str | None = None
        sse_added_total = 0
        try:
            probe_days: list[date] = []
            cur = today_cn
            for _ in range(max(lookback_days, 5)):
                if cur.weekday() < 5:
                    probe_days.append(cur)
                cur -= timedelta(days=1)
                if len(probe_days) >= 5:
                    break

            for d_obj in probe_days:
                d8 = d_obj.strftime("%Y%m%d")
                need_any = any(d8 not in sh_existing_dates[c] for c in sh_etfs)
                if not need_any and sse_latest_stat_date is not None:
                    continue
                r_sse = http.get(
                    SSE_COMMON_QUERY_URL,
                    params={
                        "isPagination": "true",
                        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                        "STAT_DATE": d_obj.isoformat(),
                        "pageHelp.pageSize": "500",
                        "pageHelp.pageNo": "1",
                        "pageHelp.beginPage": "1",
                    },
                    headers={**_DEFAULT_HEADERS, "Referer": "https://www.sse.com.cn/"},
                )
                r_sse.raise_for_status()
                body_sse = r_sse.json()
                raw_rows = body_sse.get("result") or (body_sse.get("pageHelp") or {}).get("data") or []
                parsed_map = parse_sse_etf_shares(raw_rows if isinstance(raw_rows, list) else [], set(sh_etfs))
                if parsed_map and sse_latest_stat_date is None:
                    sse_latest_stat_date = d8
                for code, items in parsed_map.items():
                    fresh = [it for it in items if it["trade_date"] not in sh_existing_dates[code]]
                    if fresh:
                        macro.upsert_rows(
                            "fund_share",
                            code,
                            fresh,
                            unique_cols=["ts_code", "trade_date"],
                            sort_col="trade_date",
                        )
                        sh_existing_dates[code].update(it["trade_date"] for it in fresh)
                        sse_added_total += len(fresh)
            summary["updated"]["SSE_ETF_SHARE"] = sse_added_total
        except Exception as exc:
            summary["errors"]["SSE_ETF_SHARE"] = str(exc)

        # 3) SZ ETF (`159919.SZ`) + any SH ETF still missing latest settlement date via Eastmoney push2
        push2_targets = list(sz_etfs) + [
            c for c in sh_etfs if sse_latest_stat_date and sse_latest_stat_date not in sh_existing_dates[c]
        ]
        if not sse_latest_stat_date:
            push2_targets = [e["ts_code"] for e in TOP_CSI300_ETFS]
        push2_share_added = 0
        for code in dict.fromkeys(push2_targets):
            try:
                body_p2 = _get_json_retry(
                    EASTMONEY_PUSH2_URL,
                    params={"secid": _ts_code_to_eastmoney_secid(code), "fields": "f57,f84,f85,f86"},
                )
                sh_row = parse_eastmoney_push2_etf_share(
                    body_p2,
                    ts_code=code,
                    share_date=sse_latest_stat_date,
                )
                if sh_row is not None:
                    df = macro.read_table("fund_share", code)
                    have = (
                        set(df["trade_date"].cast(str).to_list())
                        if df is not None and not df.is_empty() and "trade_date" in df.columns
                        else set()
                    )
                    if sh_row["trade_date"] not in have:
                        macro.upsert_rows(
                            "fund_share",
                            code,
                            [sh_row],
                            unique_cols=["ts_code", "trade_date"],
                            sort_col="trade_date",
                        )
                        push2_share_added += 1
            except Exception as exc:
                summary["errors"][f"ETF_SHARE:{code}"] = str(exc)
        summary["updated"]["PUSH2_ETF_SHARE"] = push2_share_added

        # 4) All 4 CSI 300 ETFs daily `fund_nav` from Eastmoney Tiantian Fund `f10/lsjz`
        nav_added_total = 0
        page_sz = max(min(int(lookback_days), 30), 10)
        for meta in TOP_CSI300_ETFS:
            code = meta["ts_code"]
            fund_code = code.split(".")[0]
            try:
                r_nav = http.get(
                    EASTMONEY_FUND_LSJZ_URL,
                    params={"fundCode": fund_code, "pageIndex": "1", "pageSize": str(page_sz)},
                    headers={**_DEFAULT_HEADERS, "Referer": "https://fundf10.eastmoney.com/"},
                )
                r_nav.raise_for_status()
                parsed_nav = parse_eastmoney_fund_lsjz(r_nav.json(), ts_code=code)
                df_nav = macro.read_table("fund_nav", code)
                have_nav = (
                    set(df_nav["nav_date"].cast(str).to_list())
                    if df_nav is not None and not df_nav.is_empty() and "nav_date" in df_nav.columns
                    else set()
                )
                fresh_nav = [r for r in parsed_nav if r["nav_date"] not in have_nav]
                if fresh_nav:
                    macro.upsert_rows(
                        "fund_nav",
                        code,
                        fresh_nav,
                        unique_cols=["ts_code", "nav_date"],
                        sort_col="nav_date",
                    )
                    nav_added_total += len(fresh_nav)
            except Exception as exc:
                summary["errors"][f"ETF_NAV:{code}"] = str(exc)
        summary["updated"]["ETF_NAV"] = nav_added_total
    finally:
        if own_client:
            http.close()

    return summary


def _fetch_eastmoney_report(
    client: httpx.Client,
    report_name: str,
    columns: str,
    sort_col: str,
    page_size: int = 30,
) -> list[dict[str, Any]]:
    resp = client.get(
        EASTMONEY_DATACENTER_URL,
        params={
            "reportName": report_name,
            "columns": columns,
            "sortColumns": sort_col,
            "sortTypes": "-1",
            "pageSize": str(page_size),
        },
    )
    resp.raise_for_status()
    body = resp.json()
    result = body.get("result") if isinstance(body, dict) else None
    data = result.get("data") if isinstance(result, dict) else None
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def refresh_cn_macro_free(
    macro: MacroDataStore,
    *,
    lookback_days: int = 45,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Incrementally refresh CN10Y, CSI300 PE_TTM, M1, CPI, and PPI from free official endpoints.

    Never overwrites existing Tushare rows that already carry richer columns (e.g. `float_mv`, `pb`);
    only appends newer trade dates / months missing from local Parquet tables.
    """
    summary: dict[str, Any] = {"updated": {}, "errors": {}}
    today = date.today()
    start_d = today - timedelta(days=max(lookback_days, 10))

    with httpx.Client(timeout=timeout, headers=_DEFAULT_HEADERS, follow_redirects=True) as client:
        # 1) CN10Y daily treasury yield
        try:
            raw = _fetch_eastmoney_report(
                client,
                "RPTA_WEB_TREASURYYIELD",
                "SOLAR_DATE,EMM00166466",
                "SOLAR_DATE",
                page_size=max(lookback_days, 30),
            )
            parsed = parse_eastmoney_cn10y(raw)
            existing = macro.read_table("macro", "CN10Y")
            have_dates = set(existing["trade_date"].cast(str).to_list()) if existing is not None and not existing.is_empty() else set()
            fresh = [r for r in parsed if r["trade_date"] not in have_dates]
            if fresh:
                macro.upsert_rows("macro", "CN10Y", fresh, unique_cols=["trade_date"], sort_col="trade_date")
            summary["updated"]["CN10Y"] = len(fresh)
        except Exception as exc:
            summary["errors"]["CN10Y"] = str(exc)

        # 2) CSI 300 daily PE_TTM from CSIndex official perf endpoint
        try:
            resp = client.get(
                CSINDEX_PERF_URL,
                params={
                    "indexCode": "000300",
                    "startDate": start_d.strftime("%Y%m%d"),
                    "endDate": today.strftime("%Y%m%d"),
                },
            )
            resp.raise_for_status()
            body = resp.json()
            raw_csi = body.get("data") if isinstance(body, dict) else []
            parsed_pe = parse_csindex_csi300_pe(raw_csi if isinstance(raw_csi, list) else [])
            existing_idx = macro.read_table("index_dailybasic", "000300.SH")
            existing_by_d: dict[str, dict[str, Any]] = {}
            if existing_idx is not None and not existing_idx.is_empty():
                for r in existing_idx.iter_rows(named=True):
                    td = str(r.get("trade_date") or "")[:8]
                    if td:
                        existing_by_d[td] = dict(r)
            fresh_pe: list[dict[str, Any]] = []
            for r in parsed_pe:
                td = r["trade_date"]
                prev = existing_by_d.get(td)
                if prev is None:
                    fresh_pe.append(r)
                elif prev.get("pe_ttm") is None:
                    # Enrich push2 float_mv-only row with CSIndex pe/pe_ttm without losing float_mv
                    fresh_pe.append({**prev, "pe": r["pe"], "pe_ttm": r["pe_ttm"]})
            if fresh_pe:
                macro.upsert_rows(
                    "index_dailybasic",
                    "000300.SH",
                    fresh_pe,
                    unique_cols=["ts_code", "trade_date"],
                    sort_col="trade_date",
                )
            summary["updated"]["CSI300_PE"] = len(fresh_pe)
        except Exception as exc:
            summary["errors"]["CSI300_PE"] = str(exc)

        # 3) Monthly M1/M2
        try:
            raw_m = _fetch_eastmoney_report(
                client,
                "RPT_ECONOMY_CURRENCY_SUPPLY",
                "REPORT_DATE,BASIC_CURRENCY,BASIC_CURRENCY_SAME,CURRENCY,CURRENCY_SAME",
                "REPORT_DATE",
                page_size=24,
            )
            parsed_m = parse_eastmoney_cn_m(raw_m)
            existing_m = macro.read_table("macro", "CN_M")
            have_m = set(existing_m["month"].cast(str).to_list()) if existing_m is not None and not existing_m.is_empty() else set()
            fresh_m = [r for r in parsed_m if r["month"] not in have_m]
            if fresh_m:
                macro.upsert_rows("macro", "CN_M", fresh_m, unique_cols=["month"], sort_col="month")
            summary["updated"]["CN_M"] = len(fresh_m)
        except Exception as exc:
            summary["errors"]["CN_M"] = str(exc)

        # 4) Monthly CPI
        try:
            raw_cpi = _fetch_eastmoney_report(
                client,
                "RPT_ECONOMY_CPI",
                "REPORT_DATE,NATIONAL_SAME,NATIONAL_BASE",
                "REPORT_DATE",
                page_size=24,
            )
            parsed_cpi = parse_eastmoney_cpi(raw_cpi)
            existing_cpi = macro.read_table("macro", "CN_CPI")
            have_cpi = set(existing_cpi["month"].cast(str).to_list()) if existing_cpi is not None and not existing_cpi.is_empty() else set()
            fresh_cpi = [r for r in parsed_cpi if r["month"] not in have_cpi]
            if fresh_cpi:
                macro.upsert_rows("macro", "CN_CPI", fresh_cpi, unique_cols=["month"], sort_col="month")
            summary["updated"]["CN_CPI"] = len(fresh_cpi)
        except Exception as exc:
            summary["errors"]["CN_CPI"] = str(exc)

        # 5) Monthly PPI
        try:
            raw_ppi = _fetch_eastmoney_report(
                client,
                "RPT_ECONOMY_PPI",
                "REPORT_DATE,BASE,BASE_SAME",
                "REPORT_DATE",
                page_size=24,
            )
            parsed_ppi = parse_eastmoney_ppi(raw_ppi)
            existing_ppi = macro.read_table("macro", "CN_PPI")
            have_ppi = set(existing_ppi["month"].cast(str).to_list()) if existing_ppi is not None and not existing_ppi.is_empty() else set()
            fresh_ppi = [r for r in parsed_ppi if r["month"] not in have_ppi]
            if fresh_ppi:
                macro.upsert_rows("macro", "CN_PPI", fresh_ppi, unique_cols=["month"], sort_col="month")
            summary["updated"]["CN_PPI"] = len(fresh_ppi)
        except Exception as exc:
            summary["errors"]["CN_PPI"] = str(exc)

        # 6) CSI 300 float_mv + Top-4 ETF shares & NAV (zero-token fallback when Tushare is disabled/expired)
        try:
            csi_res = refresh_csi300_etf_ratio_free(
                macro,
                lookback_days=min(lookback_days, 15),
                timeout=timeout,
                client=client,
            )
            for k, v in (csi_res.get("updated") or {}).items():
                summary["updated"][k] = v
            for k, v in (csi_res.get("errors") or {}).items():
                summary["errors"][k] = v
        except Exception as exc:
            summary["errors"]["CSI300_ETF_RATIO"] = str(exc)

    return summary
