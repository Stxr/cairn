"""Free, zero-token public Chinese macro data refresher (Eastmoney DataCenter + CSIndex).

Keeps `~/.cairn/data/macro/` up-to-date even when Tushare is disabled or expired,
strictly matching Cairn's existing Parquet schemas (`CN10Y`, `000300.SH` `index_dailybasic`,
`CN_M`, `CN_CPI`, `CN_PPI`) without creating parallel tables.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx

from cairn.data.tushare import MacroDataStore

EASTMONEY_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
CSINDEX_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"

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

    with httpx.Client(timeout=timeout, headers=_DEFAULT_HEADERS) as client:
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
            have_idx_dates = (
                set(existing_idx["trade_date"].cast(str).to_list())
                if existing_idx is not None and not existing_idx.is_empty()
                else set()
            )
            fresh_pe = [r for r in parsed_pe if r["trade_date"] not in have_idx_dates]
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

    return summary
