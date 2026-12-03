"""OpenAPI contract fuzzing & deep business-logic fuzzing for Cairn FastAPI routes.

Two complementary fuzzing layers:
  1. Schemathesis OpenAPI Fuzzing: reads FastAPI's /openapi.json and throws generated
     boundary/malformed inputs at every safe endpoint, catching unhandled 5xx crashes,
     schema drift, and secret leakage.
  2. Targeted Deep-Logic Fuzzing (Hypothesis): injects real cached symbols, strategy types,
     and global market asset IDs while fuzzing dates, periods, indicators, and params so
     fuzzing reaches deep inside BacktestEngine, PortfolioBacktestEngine, GridSearch,
     indicator calculation, and GlobalMarketService rather than bouncing at 404/422.

Control fuzz depth with env var CAIRN_FUZZ_EXAMPLES (default: 12 for fast pytest runs;
set CAIRN_FUZZ_EXAMPLES=80 for deep bug-hunting sweeps).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
import schemathesis
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings as hyp_settings, strategies as st

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_PATH = _REPO_ROOT / "scripts" / "e2e_fixture_server.py"
_SPEC = importlib.util.spec_from_file_location("cairn_e2e_fixture_server", _FIXTURE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_FIXTURE_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_FIXTURE_MOD)

# Exact (METHOD, PATH) allowlist for safe read-only & pure-computation fuzzing.
_SAFE_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/health"),
        ("GET", "/api/overview"),
        ("GET", "/api/auth/status"),
        ("GET", "/api/cache"),
        ("GET", "/api/catalog/status"),
        ("GET", "/api/symbols/search"),
        ("GET", "/api/sync/status"),
        ("GET", "/api/quota"),
        ("GET", "/api/bars"),
        ("GET", "/api/strategies"),
        ("GET", "/api/markets/global"),
        ("GET", "/api/markets/global/quotes"),
        ("GET", "/api/markets/global/timeline"),
        ("GET", "/api/markets/global/macro"),
        ("GET", "/api/markets/global/kline"),
        ("GET", "/api/markets/global/macro-history"),
        ("GET", "/api/markets/global/favorites"),
        ("GET", "/api/ops/errors"),
        ("GET", "/api/ops/report"),
        ("GET", "/api/ops/gaps"),
        ("GET", "/api/ops/audit"),
        ("GET", "/api/news"),
        ("GET", "/api/jin10/status"),
        ("GET", "/api/ai/status"),
        ("GET", "/api/ai/history"),
        ("GET", "/api/macro/csi300-etf-ratio"),
        ("GET", "/api/monitor/snapshot"),
        ("GET", "/api/watchlist"),
        ("GET", "/api/backup/status"),
        ("POST", "/api/backtest/run"),
        ("POST", "/api/backtest/batch"),
        ("POST", "/api/backtest/compare-strategies"),
        ("POST", "/api/backtest/grid"),
        ("POST", "/api/backtest/portfolio"),
    }
)

_FUZZ_TMP_DIR = Path(tempfile.mkdtemp(prefix="cairn-schemathesis-"))
_FUZZ_APP = _FIXTURE_MOD.build_fixture_app(_FUZZ_TMP_DIR)
_FUZZ_CLIENT = TestClient(_FUZZ_APP, raise_server_exceptions=False)


def _include_safe_operation(ctx: Any) -> bool:
    return (ctx.operation.method.upper(), ctx.operation.path) in _SAFE_OPERATIONS


_SCHEMA = schemathesis.openapi.from_asgi("/openapi.json", _FUZZ_APP).include(
    func=_include_safe_operation,
)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_fuzz_tmpdir():
    yield
    shutil.rmtree(_FUZZ_TMP_DIR, ignore_errors=True)


def _sanitize_offline_case(case: schemathesis.Case) -> None:
    """Keep generated fuzz cases strictly offline & bounded so no external APIs or OOM grids run."""
    path = case.operation.path
    if isinstance(case.query, dict):
        if path == "/api/symbols/search":
            case.query["allow_online"] = False
        if path == "/api/bars":
            case.query["auto_sync"] = False
        if path == "/api/backup/status":
            case.query["include_remote"] = False
        if path in (
            "/api/markets/global",
            "/api/markets/global/quotes",
            "/api/markets/global/timeline",
            "/api/markets/global/macro",
            "/api/markets/global/kline",
            "/api/markets/global/macro-history",
        ):
            case.query["force_refresh"] = False
        if path == "/api/macro/csi300-etf-ratio":
            case.query["refresh"] = False

    if isinstance(case.body, dict):
        if "auto_sync" in case.body:
            case.body["auto_sync"] = False
        if path == "/api/backtest/grid":
            for axis in ("x_values", "y_values"):
                val = case.body.get(axis)
                if isinstance(val, list) and len(val) > 5:
                    case.body[axis] = val[:5]
        if path in ("/api/backtest/batch", "/api/backtest/compare-strategies", "/api/backtest/portfolio"):
            for list_key in ("symbols", "strategies", "strategy_types", "allocations"):
                val = case.body.get(list_key)
                if isinstance(val, list) and len(val) > 4:
                    case.body[list_key] = val[:4]


_MAX_EXAMPLES = max(5, int(os.environ.get("CAIRN_FUZZ_EXAMPLES", "12")))
_HYP_COMMON = dict(
    max_examples=_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.filter_too_much,
        HealthCheck.data_too_large,
    ],
)


@hyp_settings(**_HYP_COMMON)
@_SCHEMA.parametrize()
def test_api_contract_fuzz(case: schemathesis.Case) -> None:
    """Fuzz every safe FastAPI endpoint for unhandled 5xx crashes, schema violations, and secret leaks."""
    _sanitize_offline_case(case)
    response = case.call()

    checks: tuple[Any, ...] = (
        schemathesis.checks.not_a_server_error,
        schemathesis.checks.content_type_conformance,
        schemathesis.checks.response_schema_conformance,
    )
    case.validate_response(response, checks=checks)
    assert "e2e_secret_must_never_leak" not in response.text


# --- Layer 2: Targeted Deep Business-Logic Fuzzing ---

_SEEDED_SYMBOLS = st.sampled_from(["700.HK", "AAPL.US", "399006.SZ", "510300.SH", "600519.SH", "000300.SH"])
_PERIODS = st.sampled_from(["1m", "5m", "15m", "1h", "day"])
_ADJUSTS = st.sampled_from(["none", "forward"])
_SESSIONS = st.sampled_from(["intraday", "all"])
_EDGE_DATES = st.one_of(
    st.none(),
    st.sampled_from(["", "2026-03-01", "2026-11-30", "2026-12-31", "2020-01-01", "not-a-date", "2026-02-30", "9999-12-31"]),
)
_STRATEGIES = st.sampled_from(
    ["ema_cross", "rsi_mean_reversion", "bollinger_breakout", "macd_trend", "dual_thrust", "unknown_strat"]
)


@hyp_settings(**_HYP_COMMON)
@given(
    symbol=_SEEDED_SYMBOLS,
    period=_PERIODS,
    adjust=_ADJUSTS,
    session=_SESSIONS,
    start=_EDGE_DATES,
    end=_EDGE_DATES,
    days=st.one_of(st.none(), st.integers(min_value=1, max_value=1000)),
    indicators=st.one_of(st.none(), st.sampled_from(["", "ma,vol,macd", "ma,boll,rsi,kdj", "invalid_ind,ma"])),
)
def test_deep_fuzz_bars_endpoint(
    symbol: str,
    period: str,
    adjust: str,
    session: str,
    start: str | None,
    end: str | None,
    days: int | None,
    indicators: str | None,
) -> None:
    params: dict[str, Any] = {
        "symbol": symbol,
        "period": period,
        "adjust": adjust,
        "session": session,
        "auto_sync": "false",
    }
    if start is not None:
        params["start"] = start
    if end is not None:
        params["end"] = end
    if days is not None:
        params["days"] = days
    if indicators is not None:
        params["indicators"] = indicators

    res = _FUZZ_CLIENT.get("/api/bars", params=params)
    assert res.status_code < 500, f"5xx on /api/bars params={params}: {res.status_code} {res.text[:400]}"


@hyp_settings(**_HYP_COMMON)
@given(
    symbol=_SEEDED_SYMBOLS,
    period=st.sampled_from(["1m", "day"]),
    strategy_type=_STRATEGIES,
    start=_EDGE_DATES,
    end=_EDGE_DATES,
    days=st.one_of(st.none(), st.sampled_from([1, 7, 30, 365])),
    capital=st.sampled_from([100.0, 10_000.0, 1_000_000.0]),
    position_pct=st.sampled_from([0.1, 0.5, 0.995, 1.0]),
    slippage_bps=st.sampled_from([0.0, 2.0, 50.0]),
    cash_yield_annual=st.sampled_from([0.0, 0.02, 0.2]),
    params_override=st.sampled_from(
        [
            {},
            {"fast_period": 5, "slow_period": 15},
            {"fast_period": 20, "slow_period": 5},
            {"fast_period": 0, "slow_period": -1},
            {"fast_period": "bad_type"},
        ]
    ),
)
def test_deep_fuzz_backtest_run(
    symbol: str,
    period: str,
    strategy_type: str,
    start: str | None,
    end: str | None,
    days: int | None,
    capital: float,
    position_pct: float,
    slippage_bps: float,
    cash_yield_annual: float,
    params_override: dict[str, Any],
) -> None:
    payload: dict[str, Any] = {
        "symbol": symbol,
        "period": period,
        "strategy_type": strategy_type,
        "params": params_override,
        "start": start,
        "end": end,
        "days": days,
        "capital": capital,
        "position_pct": position_pct,
        "slippage_bps": slippage_bps,
        "cash_yield_annual": cash_yield_annual,
        "auto_sync": False,
    }
    res = _FUZZ_CLIENT.post("/api/backtest/run", json=payload)
    assert res.status_code < 500, f"5xx on /api/backtest/run payload={payload}: {res.status_code} {res.text[:400]}"


@hyp_settings(**_HYP_COMMON)
@given(
    asset_id=st.sampled_from(["SZZS", "SPX", "XAU", "XAG", "US10Y", "CN10Y", "UNKNOWN_ASSET"]),
    period=st.sampled_from(["day", "1h", "5m", "1m", "bad_period"]),
    as_of=_EDGE_DATES,
    intraday_only=st.booleans(),
    indicators=st.one_of(st.none(), st.sampled_from(["ma,macd", "boll,rsi,kdj", "unknown"])),
)
def test_deep_fuzz_global_market_kline(
    asset_id: str,
    period: str,
    as_of: str | None,
    intraday_only: bool,
    indicators: str | None,
) -> None:
    params: dict[str, Any] = {
        "asset_id": asset_id,
        "period": period,
        "intraday_only": str(intraday_only).lower(),
        "force_refresh": "false",
    }
    if as_of is not None:
        params["as_of"] = as_of
    if indicators is not None:
        params["indicators"] = indicators

    res = _FUZZ_CLIENT.get("/api/markets/global/kline", params=params)
    assert res.status_code < 500, f"5xx on /api/markets/global/kline params={params}: {res.status_code} {res.text[:400]}"


@hyp_settings(**_HYP_COMMON)
@given(
    indicator_id=st.sampled_from(
        ["CNN_FNG", "CRYPTO_FNG", "GOLD_SILVER_RATIO", "US_CN_SPREAD", "TEMP_HK", "US_CPI", "CN_CPI", "UNKNOWN_IND"]
    ),
    as_of=_EDGE_DATES,
    days=st.sampled_from([30, 90, 365, 1095]),
)
def test_deep_fuzz_global_macro_history(
    indicator_id: str,
    as_of: str | None,
    days: int,
) -> None:
    params: dict[str, Any] = {
        "indicator_id": indicator_id,
        "days": days,
        "force_refresh": "false",
    }
    if as_of is not None:
        params["as_of"] = as_of

    res = _FUZZ_CLIENT.get("/api/markets/global/macro-history", params=params)
    assert res.status_code < 500, f"5xx on /api/markets/global/macro-history params={params}: {res.status_code} {res.text[:400]}"
