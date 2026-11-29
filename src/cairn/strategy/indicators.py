"""Pure-Python O(N) common technical indicator calculations shared by Web research & strategies."""

from __future__ import annotations

import math
from typing import Any

from cairn.core.models import Bar
from cairn.strategy.base import calc_ema_series

SUPPORTED_COMMON_INDICATORS: tuple[str, ...] = (
    "ma",
    "ema",
    "boll",
    "vwap",
    "vol",
    "macd",
    "rsi",
    "kdj",
    "mfi",
    "rvol",
)


def _rolling_sma(values: list[float], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return out
    acc = sum(values[:period])
    out[period - 1] = acc / period
    for i in range(period, n):
        acc += values[i] - values[i - period]
        out[i] = acc / period
    return out


def _points(times: list[int], values: list[float | None], digits: int = 4) -> list[dict[str, Any]]:
    pts: list[dict[str, Any]] = []
    for t, v in zip(times, values):
        if v is not None and math.isfinite(v):
            pts.append({"time": t, "value": round(v, digits)})
    return pts


def _calc_boll_series(
    closes: list[float], period: int = 20, num_std: float = 2.0
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    n = len(closes)
    upper: list[float | None] = [None] * n
    mid: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if n < period or period <= 1:
        return upper, mid, lower

    sum_x = sum(closes[:period])
    sum_x2 = sum(x * x for x in closes[:period])
    for i in range(period - 1, n):
        if i >= period:
            add_v = closes[i]
            rem_v = closes[i - period]
            sum_x += add_v - rem_v
            sum_x2 += add_v * add_v - rem_v * rem_v
        m = sum_x / period
        var = max(0.0, (sum_x2 / period) - m * m)
        std = math.sqrt(var)
        mid[i] = m
        upper[i] = m + num_std * std
        lower[i] = m - num_std * std
    return upper, mid, lower


def _calc_vwap_series(bars: list[Bar]) -> list[float | None]:
    """Session-reset VWAP for intraday bars; 20-bar rolling VWAP for daily+ bars."""
    if not bars:
        return []
    is_intraday = bars[0].period.is_intraday
    n = len(bars)
    out: list[float | None] = [None] * n

    if is_intraday:
        cur_day = None
        cum_pv = 0.0
        cum_v = 0.0
        for i, b in enumerate(bars):
            day_key = b.timestamp.date()
            if day_key != cur_day:
                cur_day = day_key
                cum_pv = 0.0
                cum_v = 0.0
            tp = (b.high + b.low + b.close) / 3.0
            vol = float(max(b.volume, 0))
            cum_pv += tp * vol
            cum_v += vol
            out[i] = (cum_pv / cum_v) if cum_v > 0.0 else b.close
        return out

    # Daily / Weekly / Monthly -> rolling 20-bar VWAP
    window = 20
    tps = [(b.high + b.low + b.close) / 3.0 for b in bars]
    vols = [float(max(b.volume, 0)) for b in bars]
    pvs = [tp * v for tp, v in zip(tps, vols)]
    cum_pv = 0.0
    cum_v = 0.0
    for i in range(n):
        cum_pv += pvs[i]
        cum_v += vols[i]
        if i >= window:
            cum_pv -= pvs[i - window]
            cum_v -= vols[i - window]
        if i >= window - 1:
            out[i] = (cum_pv / cum_v) if cum_v > 0.0 else bars[i].close
    return out


def _calc_macd_series(
    closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    n = len(closes)
    if n < slow:
        return [None] * n, [None] * n, [None] * n
    ema_fast = calc_ema_series(closes, fast)
    ema_slow = calc_ema_series(closes, slow)
    dif_raw = [f - s for f, s in zip(ema_fast, ema_slow)]
    dea_raw = calc_ema_series(dif_raw, signal)
    dif: list[float | None] = [None] * n
    dea: list[float | None] = [None] * n
    hist: list[float | None] = [None] * n
    for i in range(slow - 1, n):
        dif[i] = dif_raw[i]
        dea[i] = dea_raw[i]
        hist[i] = (dif_raw[i] - dea_raw[i]) * 2.0
    return dif, dea, hist


def _calc_rsi_series(closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < period + 1:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0.0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0.0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def _calc_kdj_series(
    bars: list[Bar], period: int = 9
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    n = len(bars)
    ks: list[float | None] = [None] * n
    ds: list[float | None] = [None] * n
    js: list[float | None] = [None] * n
    if n < period:
        return ks, ds, js

    k_val = 50.0
    d_val = 50.0
    for i in range(period - 1, n):
        win = bars[i - period + 1 : i + 1]
        low_n = min(b.low for b in win)
        high_n = max(b.high for b in win)
        rsv = ((bars[i].close - low_n) / (high_n - low_n) * 100.0) if (high_n - low_n) > 1e-12 else 50.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val
        ks[i] = k_val
        ds[i] = d_val
        js[i] = j_val
    return ks, ds, js


def _calc_mfi_series(bars: list[Bar], period: int = 14) -> list[float | None]:
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < period + 1:
        return out
    tps = [(b.high + b.low + b.close) / 3.0 for b in bars]
    pos_mf = [0.0] * n
    neg_mf = [0.0] * n
    for i in range(1, n):
        raw = tps[i] * float(max(bars[i].volume, 0))
        if tps[i] > tps[i - 1]:
            pos_mf[i] = raw
        elif tps[i] < tps[i - 1]:
            neg_mf[i] = raw

    pos_sum = sum(pos_mf[1 : period + 1])
    neg_sum = sum(neg_mf[1 : period + 1])
    for i in range(period, n):
        if i > period:
            pos_sum += pos_mf[i] - pos_mf[i - period]
            neg_sum += neg_mf[i] - neg_mf[i - period]
        if neg_sum <= 1e-12:
            out[i] = 100.0 if pos_sum > 0.0 else 50.0
        else:
            out[i] = 100.0 - (100.0 / (1.0 + pos_sum / neg_sum))
    return out


def _calc_rvol_series(volumes: list[float], period: int = 20) -> list[float | None]:
    sma = _rolling_sma(volumes, period)
    out: list[float | None] = [None] * len(volumes)
    for i, (v, avg) in enumerate(zip(volumes, sma)):
        if avg is not None and avg > 0.0:
            out[i] = v / avg
    return out


def compute_common_indicators(
    bars: list[Bar],
    requested: list[str] | tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Compute requested common technical indicator series for charting in Web research view."""
    if not bars or not requested:
        return {}

    wanted = {k.strip().lower() for k in requested if k and k.strip()}
    times = [int(b.timestamp.timestamp()) for b in bars]
    closes = [float(b.close) for b in bars]
    volumes = [float(max(b.volume, 0)) for b in bars]

    result: dict[str, dict[str, Any]] = {}

    if "ma" in wanted:
        for p, color in ((5, "#38bdf8"), (10, "#f59e0b"), (20, "#a78bfa"), (60, "#2dd4bf")):
            pts = _points(times, _rolling_sma(closes, p))
            if pts:
                result[f"ma_{p}"] = {
                    "pane": "main",
                    "group": "ma",
                    "series_type": "line",
                    "color": color,
                    "points": pts,
                }

    if "ema" in wanted:
        for p, color in ((12, "#22d3ee"), (26, "#fb923c"), (60, "#c084fc")):
            if len(closes) >= p:
                ema_vals = calc_ema_series(closes, p)
                padded: list[float | None] = [None] * (p - 1) + ema_vals[p - 1 :]
                pts = _points(times, padded)
                if pts:
                    result[f"ema_{p}"] = {
                        "pane": "main",
                        "group": "ema",
                        "series_type": "line",
                        "color": color,
                        "points": pts,
                    }

    if "boll" in wanted:
        upper, mid, lower = _calc_boll_series(closes, 20, 2.0)
        for name, series, color in (
            ("boll_upper", upper, "#fb7185"),
            ("boll_mid", mid, "#38bdf8"),
            ("boll_lower", lower, "#34d399"),
        ):
            pts = _points(times, series)
            if pts:
                result[name] = {
                    "pane": "main",
                    "group": "boll",
                    "series_type": "line",
                    "color": color,
                    "points": pts,
                }

    if "vwap" in wanted:
        pts = _points(times, _calc_vwap_series(bars))
        if pts:
            result["vwap"] = {
                "pane": "main",
                "group": "vwap",
                "series_type": "line",
                "color": "#eab308",
                "points": pts,
            }

    if "vol" in wanted:
        for p, color in ((5, "#f59e0b"), (20, "#38bdf8")):
            pts = _points(times, _rolling_sma(volumes, p), digits=2)
            if pts:
                result[f"vol_ma{p}"] = {
                    "pane": "volume",
                    "group": "volume",
                    "series_type": "line",
                    "color": color,
                    "points": pts,
                }

    if "macd" in wanted:
        dif, dea, hist = _calc_macd_series(closes, 12, 26, 9)
        pts_hist = _points(times, hist, digits=4)
        pts_dif = _points(times, dif, digits=4)
        pts_dea = _points(times, dea, digits=4)
        if pts_hist:
            result["macd_hist"] = {
                "pane": "sub",
                "group": "macd",
                "series_type": "histogram",
                "color": "#10b981",
                "points": pts_hist,
            }
        if pts_dif:
            result["macd_dif"] = {
                "pane": "sub",
                "group": "macd",
                "series_type": "line",
                "color": "#38bdf8",
                "points": pts_dif,
            }
        if pts_dea:
            result["macd_dea"] = {
                "pane": "sub",
                "group": "macd",
                "series_type": "line",
                "color": "#f59e0b",
                "points": pts_dea,
            }

    if "rsi" in wanted:
        pts = _points(times, _calc_rsi_series(closes, 14), digits=2)
        if pts:
            result["rsi_14"] = {
                "pane": "sub",
                "group": "rsi",
                "series_type": "line",
                "color": "#c084fc",
                "points": pts,
            }

    if "kdj" in wanted:
        ks, ds, js = _calc_kdj_series(bars, 9)
        for name, series, color in (
            ("kdj_k", ks, "#38bdf8"),
            ("kdj_d", ds, "#f59e0b"),
            ("kdj_j", js, "#f472b6"),
        ):
            pts = _points(times, series, digits=2)
            if pts:
                result[name] = {
                    "pane": "sub",
                    "group": "kdj",
                    "series_type": "line",
                    "color": color,
                    "points": pts,
                }

    if "mfi" in wanted:
        pts = _points(times, _calc_mfi_series(bars, 14), digits=2)
        if pts:
            result["mfi_14"] = {
                "pane": "sub",
                "group": "mfi",
                "series_type": "line",
                "color": "#a78bfa",
                "points": pts,
            }

    if "rvol" in wanted:
        pts = _points(times, _calc_rvol_series(volumes, 20), digits=2)
        if pts:
            result["rvol"] = {
                "pane": "sub",
                "group": "rvol",
                "series_type": "line",
                "color": "#2dd4bf",
                "points": pts,
            }

    return result
