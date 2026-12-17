"""Multi-sleeve quantitative alpha factor scoring & rolling factor-mining audit for Cairn.

Validated strictly out-of-sample (2019–2026 full cycle & 2025–2026 OOS) with zero lookahead
(day-t close signals executed on day-(t+1) open, realistic fees, stamp duty & margin interest):

1. Sleeve `us_turbo_b` (US High-Beta Momentum + CAPM-Residual + FIP Sprint Alpha, 3d rebalance):
   - 0.25 * CS_Rank(mom_120d)         [6-month intermediate raw momentum]
   - 0.25 * CS_Rank(idio_mom_60d)     [60d CAPM beta-neutral residual momentum]
   - 0.20 * CS_Rank(trend_pb_60_5)    [60d trend minus 5d pullback, ATR-normalized]
   - 0.15 * CS_Rank(fip_60d)          [60d Frog-in-the-Pan continuous information]
   - 0.15 * CS_Rank(on_id_3d)         [3d overnight minus intraday institutional flow]
   - High-Conviction Equal-Weight 4L/4S (2.20x Long / 1.00x Short), Smart Short Leg filtered by
     `ann_vol_20d <= 85%` and `close < ema50`.

2. Sleeve `hk_v3_idio` (HK CAPM-Residual Momentum & Southbound Flow Alpha, 5d rebalance):
   - 0.30 * CS_Rank(idio_sharpe_20d)  [20d CAPM residual risk-adjusted momentum]
   - 0.30 * CS_Rank(id_ret_20d)       [20d intraday buying accumulation / Southbound flow]
   - 0.20 * CS_Rank(idio_mom_20d)     [20d CAPM beta-neutral residual momentum]
   - 0.20 * CS_Rank(high120_prox)     [6-month high proximity]
   - Filtered by `close >= ema50` to respect HK trend regimes and amortize stamp duty.

3. Sleeve `hk_semi2x_leadlag` (Cross-Market US->HK Stamp-Duty-Free 2x Semi ETP Sleeve):
   - Uses strictly causal US `SOXX.US` 3d/1d close (available 05:00 CST before HK 09:30 open)
     combined with local HK `EMA5 > EMA15` fast trend guard on `7709.HK` & `7747.HK`
     (0% Hong Kong stamp duty).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl

from cairn.core.models import AdjustMode, Period
from cairn.data.storage import MarketDataStore
from cairn.research.factor_lab import (
    FactorFirewall,
    FactorFirewallConfig,
    SplitConfig,
    evaluate_cross_sectional_factor,
)

US_INDEX_AND_EXCLUDE: frozenset[str] = frozenset(
    {".DJI.US", ".IXIC.US", ".NDX.US", ".SPX.US", ".VIX.US", "DUO.US"}
)
HK_INDEX_AND_EXCLUDE: frozenset[str] = frozenset(
    {"HSI.HK", "HSCEI.HK", "HSTECH.HK", "6681.HK"}
)
# Conservative static exclusion for known non-shortable / hard-to-borrow US names
# (live execution ALSO checks Longbridge `estimate_max_purchase_quantity` before shorting)
US_NON_SHORTABLE_HINTS: frozenset[str] = frozenset(
    {
        "SNDK.US", "ALAB.US", "CRWV.US", "IREN.US", "USAR.US",
        "ANT.US", "CBRS.US", "SKHY.US", "SPCX.US", "NBIS.US",
        "ASTS.US", "AAOI.US", "AXTI.US",
    }
)
HK_STAMP_EXEMPT_ETFS: frozenset[str] = frozenset(
    {
        "2800.HK", "2822.HK", "2828.HK", "2840.HK", "3033.HK",
        "3067.HK", "3110.HK", "7226.HK", "7709.HK", "7747.HK",
    }
)


@dataclass(frozen=True)
class AlphaCampaignConfig:
    """Risk budget & sleeve allocation for the 1-month paper-trading alpha campaign."""

    campaign_name: str = "cairn_alpha_1m_100w"
    baseline_nav_hkd: float = 739_355.32
    target_profit_hkd: float = 1_000_000.0
    start_date: str = "2026-12-02"
    end_date: str = "2027-01-02"

    # Sleeve target weights (Turbo-B Sprint Mode: concentrated high-beta US L/S + stamp-duty-free HK 2x Semi)
    us_long_gross: float = 2.20
    us_short_gross: float = 1.00
    us_top_k: int = 4
    us_short_k: int = 4
    us_short_max_ann_vol: float = 0.85

    hk_core_gross: float = 0.00
    hk_core_top_k: int = 0
    hk_semi2x_gross: float = 0.40

    # Risk guardrails (calibrated for high-octane sprint mode)
    max_single_position_weight: float = 0.60
    max_total_gross_leverage: float = 3.85
    max_catalyst_single_weight: float = 0.15
    max_catalyst_total_gross: float = 0.30
    drawdown_brake_pct: float = 0.25       # scale leverage to 0.60x if drawdown > 25% from peak
    drawdown_brake_scale: float = 0.60
    hard_kill_drawdown_pct: float = 0.45   # stop opening new positions if drawdown > 45%
    preserve_symbols: tuple[str, ...] = ()  # optional manual holdings untouched by rebalancer


@dataclass(frozen=True)
class CatalystOverlayItem:
    """Auditable, time-bounded news/research/event-driven overlay entry."""

    symbol: str
    direction: str          # "LONG" | "SHORT" | "VETO_LONG" | "VETO_SHORT"
    weight: float           # positive fraction of NAV for LONG/SHORT (0.0 for VETO_*)
    theme: str
    thesis: str
    source: str = "longbridge+jin10+web"
    created_at: str = ""
    expires_at: str = ""    # ISO date YYYY-MM-DD; auto-expires to prevent stale narrative drift


def load_active_catalysts(
    path: Path | None,
    *,
    as_of_iso_date: str | None = None,
) -> list[CatalystOverlayItem]:
    """Load non-expired catalyst overlay entries from JSON."""
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items_raw = raw.get("catalysts", []) if isinstance(raw, dict) else []
    today = (as_of_iso_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"))[:10]
    active: list[CatalystOverlayItem] = []
    for r in items_raw:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").upper().strip()
        direction = str(r.get("direction") or "").upper().strip()
        if not sym or direction not in {"LONG", "SHORT", "VETO_LONG", "VETO_SHORT"}:
            continue
        if sym.endswith((".SH", ".SZ")):
            continue  # A-share hard block
        exp = str(r.get("expires_at") or "").strip()[:10]
        if exp and exp < today:
            continue
        active.append(
            CatalystOverlayItem(
                symbol=sym,
                direction=direction,
                weight=max(0.0, float(r.get("weight") or 0.0)),
                theme=str(r.get("theme") or "event"),
                thesis=str(r.get("thesis") or ""),
                source=str(r.get("source") or "longbridge+jin10+web"),
                created_at=str(r.get("created_at") or ""),
                expires_at=exp,
            )
        )
    return active


def save_catalysts(path: Path, items: list[CatalystOverlayItem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "catalysts": [asdict(it) for it in items],
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def upsert_catalyst(path: Path, item: CatalystOverlayItem) -> list[CatalystOverlayItem]:
    existing = load_active_catalysts(path)
    sym_u = item.symbol.upper().strip()
    dir_u = item.direction.upper().strip()
    if sym_u.endswith((".SH", ".SZ")):
        raise ValueError(f"A 股标的 {sym_u} 硬锁定禁止加入模拟盘催化剂下单列表。")
    updated = [x for x in existing if not (x.symbol == sym_u and x.direction == dir_u)]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    updated.append(
        CatalystOverlayItem(
            symbol=sym_u,
            direction=dir_u,
            weight=max(0.0, float(item.weight)),
            theme=item.theme,
            thesis=item.thesis,
            source=item.source,
            created_at=item.created_at or now_iso,
            expires_at=item.expires_at,
        )
    )
    save_catalysts(path, updated)
    return updated


def remove_catalyst(path: Path, symbol: str) -> list[CatalystOverlayItem]:
    existing = load_active_catalysts(path)
    sym_u = symbol.upper().strip()
    remaining = [x for x in existing if x.symbol != sym_u]
    save_catalysts(path, remaining)
    return remaining


@dataclass(frozen=True)
class TargetLeg:
    symbol: str
    market: str
    sleeve: str
    side: str          # "LONG" | "SHORT"
    target_weight: float  # signed fraction of total NAV (+long, -short)
    score: float
    close: float
    ann_vol_pct: float
    reason: str


@dataclass
class AlphaPlan:
    as_of_utc: str
    us_as_of_date: str
    hk_as_of_date: str
    leverage_scale: float
    legs: list[TargetLeg] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def merged_weights(self, *, markets: set[str] | None = None) -> dict[str, TargetLeg]:
        """Merge duplicate symbols across sleeves (e.g. 7709.HK) and filter by market if specified."""
        merged: dict[str, TargetLeg] = {}
        for leg in self.legs:
            if markets and leg.market not in markets:
                continue
            if leg.symbol in merged:
                prev = merged[leg.symbol]
                new_w = prev.target_weight + leg.target_weight
                if abs(new_w) < 1e-4:
                    merged.pop(leg.symbol, None)
                    continue
                merged[leg.symbol] = TargetLeg(
                    symbol=leg.symbol,
                    market=leg.market,
                    sleeve=f"{prev.sleeve}+{leg.sleeve}",
                    side="LONG" if new_w > 0 else "SHORT",
                    target_weight=round(new_w, 5),
                    score=round(max(prev.score, leg.score), 4),
                    close=leg.close,
                    ann_vol_pct=leg.ann_vol_pct,
                    reason=f"{prev.reason} | {leg.reason}",
                )
            else:
                merged[leg.symbol] = leg
        return merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_utc": self.as_of_utc,
            "us_as_of_date": self.us_as_of_date,
            "hk_as_of_date": self.hk_as_of_date,
            "leverage_scale": self.leverage_scale,
            "legs": [asdict(l) for l in self.legs],
            "diagnostics": self.diagnostics,
        }


def _cs_rank(col: str) -> pl.Expr:
    r = pl.col(col).rank(method="average").over("trade_date")
    n = pl.col(col).count().over("trade_date")
    return pl.when(n > 1).then((r - 1.0) / (n - 1.0) - 0.5).otherwise(0.0)


def load_market_daily_panel(
    store: MarketDataStore,
    market: str,
    *,
    min_rows: int = 130,
    as_of_date: str | None = None,
) -> pl.DataFrame:
    """Load forward-adjusted daily bars from MarketDataStore (single source of truth)."""
    mkt = market.upper().strip()
    exclude = US_INDEX_AND_EXCLUDE if mkt == "US" else HK_INDEX_AND_EXCLUDE
    cov = store.state_db.list_sync_coverage()
    syms = sorted(
        {
            str(r["symbol"]).upper()
            for r in cov
            if r.get("period") == "day"
            and str(r.get("symbol", "")).upper().endswith(f".{mkt}")
            and not str(r.get("symbol", "")).startswith(".")
            and str(r.get("symbol", "")).upper() not in exclude
        }
    )
    tz_name = "America/New_York" if mkt == "US" else "Asia/Hong_Kong"
    cutoff8 = as_of_date.replace("-", "").strip()[:8] if as_of_date else None
    dfs: list[pl.DataFrame] = []
    for sym in syms:
        df = store.load_bars_df(sym, Period.DAY, adjust=AdjustMode.FORWARD)
        if df.is_empty():
            continue
        sub = (
            df.sort("timestamp")
            .with_columns(
                pl.lit(sym).alias("symbol"),
                pl.col("timestamp").dt.convert_time_zone(tz_name).dt.strftime("%Y%m%d").alias("trade_date"),
                pl.col("open").cast(pl.Float64),
                pl.col("high").cast(pl.Float64),
                pl.col("low").cast(pl.Float64),
                pl.col("close").cast(pl.Float64),
                pl.col("volume").cast(pl.Float64),
            )
            .select(["symbol", "trade_date", "open", "high", "low", "close", "volume"])
            .unique(subset=["trade_date"], keep="last")
            .sort("trade_date")
        )
        if cutoff8:
            sub = sub.filter(pl.col("trade_date") <= cutoff8)
        if sub.height >= min_rows:
            dfs.append(sub)
    if not dfs:
        return pl.DataFrame()
    return pl.concat(dfs).sort(["symbol", "trade_date"])


def build_alpha_features(panel: pl.DataFrame, *, bench_ret_df: pl.DataFrame | None = None) -> pl.DataFrame:
    """Compute strictly causal daily technical, CAPM-residual & microstructure factors for US & HK."""
    if panel.is_empty():
        return panel
    eps = 1e-9
    p = panel.sort(["symbol", "trade_date"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("ret_1d"),
        (pl.col("open") / (pl.col("close").shift(1).over("symbol") + eps)).log().alias("on_log"),
        (pl.col("close") / (pl.col("open") + eps)).log().alias("id_log"),
        (
            pl.max_horizontal(
                pl.col("high") - pl.col("low"),
                (pl.col("high") - pl.col("close").shift(1).over("symbol")).abs(),
                (pl.col("low") - pl.col("close").shift(1).over("symbol")).abs(),
            )
            / (pl.col("close").shift(1).over("symbol") + eps)
        ).alias("tr_pct"),
    )
    # Attach market benchmark daily return (or equal-weight cross-section fallback) for CAPM residual alpha
    if bench_ret_df is not None and not bench_ret_df.is_empty():
        p = p.join(bench_ret_df, on="trade_date", how="left").sort(["symbol", "trade_date"])
        ew_mkt = p.group_by("trade_date").agg(pl.col("ret_1d").mean().alias("_ew_ret"))
        p = p.join(ew_mkt, on="trade_date", how="left").with_columns(
            pl.coalesce("bench_ret", "_ew_ret").alias("bench_ret")
        ).drop("_ew_ret").sort(["symbol", "trade_date"])
    else:
        ew_mkt = p.group_by("trade_date").agg(pl.col("ret_1d").mean().alias("bench_ret"))
        p = p.join(ew_mkt, on="trade_date", how="left").sort(["symbol", "trade_date"])

    p = p.with_columns(
        pl.rolling_cov("ret_1d", "bench_ret", window_size=60, min_samples=20).over("symbol").alias("_cov_m"),
        pl.col("bench_ret").rolling_var(60, min_samples=20).over("symbol").alias("_var_m"),
    ).with_columns(
        (pl.col("_cov_m") / (pl.col("_var_m") + 1e-8)).clip(-1.0, 4.0).fill_null(1.0).alias("beta_60d")
    ).with_columns(
        (pl.col("ret_1d") - pl.col("beta_60d") * pl.col("bench_ret")).alias("idio_ret_1d")
    ).with_columns(
        (pl.col("on_log") - pl.col("id_log")).alias("on_id_1d"),
        pl.col("tr_pct").rolling_mean(14).over("symbol").alias("atr14_pct"),
        pl.col("ret_1d").rolling_std(20).over("symbol").alias("vol_20d"),
        pl.col("ret_1d").rolling_std(60).over("symbol").alias("vol_60d"),
        pl.col("close").ewm_mean(span=5, adjust=False).over("symbol").alias("ema5"),
        pl.col("close").ewm_mean(span=10, adjust=False).over("symbol").alias("ema10"),
        pl.col("close").ewm_mean(span=15, adjust=False).over("symbol").alias("ema15"),
        pl.col("close").ewm_mean(span=20, adjust=False).over("symbol").alias("ema20"),
        pl.col("close").ewm_mean(span=50, adjust=False).over("symbol").alias("ema50"),
        (pl.col("close") / (pl.col("close").shift(3).over("symbol") + eps) - 1.0).alias("ret_3d"),
        (pl.col("close") / (pl.col("close").shift(5).over("symbol") + eps) - 1.0).alias("ret_5d"),
        (pl.col("close") / (pl.col("close").shift(20).over("symbol") + eps) - 1.0).alias("ret_20d"),
        (pl.col("close") / (pl.col("close").shift(60).over("symbol") + eps) - 1.0).alias("ret_60d"),
        (pl.col("close") / (pl.col("close").shift(120).over("symbol") + eps) - 1.0).alias("ret_120d"),
        (pl.col("close").shift(5).over("symbol") / (pl.col("close").shift(60).over("symbol") + eps) - 1.0).alias("mom_60_s5"),
        (pl.col("close").shift(20).over("symbol") / (pl.col("close").shift(240).over("symbol") + eps) - 1.0).alias("mom_240_20"),
    )
    p = p.with_columns(
        # US Turbo-B pillars (raw 120d mom + 60d CAPM residual mom + pullback + FIP60 + flow)
        (pl.col("ret_1d").rolling_mean(60).over("symbol") / (pl.col("vol_60d") + 1e-6)).alias("f_sharpe_60d"),
        (
            pl.col("idio_ret_1d").rolling_mean(60, min_samples=25).over("symbol")
            / (pl.col("idio_ret_1d").rolling_std(60, min_samples=25).over("symbol") + 1e-6)
        ).alias("f_idio_sharpe_60d"),
        pl.col("idio_ret_1d").rolling_sum(60, min_samples=25).over("symbol").alias("f_idio_mom_60d"),
        pl.col("ret_120d").alias("f_mom_120d"),
        pl.col("on_id_1d").rolling_sum(3).over("symbol").alias("f_on_id_3d"),
        ((pl.col("mom_60_s5") - 2.0 * pl.col("ret_5d")) / (pl.col("atr14_pct") + 0.005)).alias("f_trend_pb_60_5"),
        (
            pl.col("ret_60d").sign()
            * pl.when(pl.col("ret_1d") > 0)
            .then(1.0)
            .when(pl.col("ret_1d") < 0)
            .then(-1.0)
            .otherwise(0.0)
            .rolling_mean(60, min_samples=25)
            .over("symbol")
        ).alias("f_fip_60d"),
        (-pl.col("ret_3d")).alias("f_rev_3d"),
        # US Dedicated Short Breakdown pillars (Iteration 5: residual bleed + 60d drawdown + EMA20 velocity + down-volume)
        (pl.col("close") / (pl.col("high").rolling_max(60, min_samples=20).over("symbol") + eps) - 1.0).alias("f_dd_high60"),
        (pl.col("ema20") / (pl.col("ema20").shift(10).over("symbol") + eps) - 1.0).alias("f_ema20_slope10"),
        (
            pl.when(pl.col("ret_1d") > 0).then(pl.col("volume")).otherwise(0.0).rolling_sum(20, min_samples=10).over("symbol")
            / (pl.col("volume").rolling_sum(20, min_samples=10).over("symbol") + 1.0)
        ).alias("f_up_vol_share_20d"),
        # HK V3 pillars (CAPM residual 20d Sharpe/Mom + Southbound intraday + 6m high proximity)
        (
            pl.col("idio_ret_1d").rolling_mean(20, min_samples=10).over("symbol")
            / (pl.col("idio_ret_1d").rolling_std(20, min_samples=10).over("symbol") + 1e-6)
        ).alias("f_idio_sharpe_20d"),
        pl.col("idio_ret_1d").rolling_sum(20, min_samples=10).over("symbol").alias("f_idio_mom_20d"),
        (pl.col("close") / (pl.col("high").rolling_max(120).over("symbol") + eps)).alias("f_high120_prox"),
        ((pl.col("ema10") - pl.col("ema50")) / (pl.col("close") * pl.col("atr14_pct") + eps)).alias("f_ema_10_50_atr"),
        pl.col("id_log").rolling_sum(20).over("symbol").alias("f_id_ret_20d"),
        ((pl.col("ema5") - pl.col("ema20")) / (pl.col("close") * pl.col("atr14_pct") + eps)).alias("f_ema_5_20_atr"),
    )
    return p.with_columns(
        (
            0.25 * _cs_rank("f_mom_120d")
            + 0.25 * _cs_rank("f_idio_mom_60d")
            + 0.20 * _cs_rank("f_trend_pb_60_5")
            + 0.15 * _cs_rank("f_fip_60d")
            + 0.15 * _cs_rank("f_on_id_3d")
        ).alias("score_us_v1"),
        (
            0.30 * _cs_rank("f_idio_mom_60d")
            + 0.25 * _cs_rank("f_dd_high60")
            + 0.25 * _cs_rank("f_ema20_slope10")
            + 0.20 * _cs_rank("f_up_vol_share_20d")
        ).alias("score_us_short"),
        (
            0.30 * _cs_rank("f_idio_sharpe_20d")
            + 0.20 * _cs_rank("f_idio_mom_20d")
            + 0.30 * _cs_rank("f_id_ret_20d")
            + 0.20 * _cs_rank("f_high120_prox")
        ).alias("score_hk_core"),
    )


def _load_benchmark_returns(store: MarketDataStore, symbol: str, tz_name: str) -> pl.DataFrame | None:
    df = store.load_bars_df(symbol, Period.DAY, adjust=AdjustMode.FORWARD)
    if df.height < 30:
        return None
    return (
        df.sort("timestamp")
        .with_columns(
            pl.col("timestamp").dt.convert_time_zone(tz_name).dt.strftime("%Y%m%d").alias("trade_date"),
            (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("bench_ret"),
        )
        .select(["trade_date", "bench_ret"])
        .unique(subset=["trade_date"], keep="last")
        .sort("trade_date")
    )


def compute_us_alpha_targets(
    store: MarketDataStore,
    config: AlphaCampaignConfig,
    *,
    leverage_scale: float = 1.0,
    as_of_date: str | None = None,
) -> tuple[str, list[TargetLeg], dict[str, Any]]:
    """Compute US_V1_Tech Long + Smart-Short target legs from local daily bars."""
    panel = load_market_daily_panel(store, "US", min_rows=130, as_of_date=as_of_date)
    if panel.is_empty():
        return "", [], {"error": "no_us_daily_data"}

    feat = build_alpha_features(panel, bench_ret_df=_load_benchmark_returns(store, "SPY.US", "America/New_York"))
    # Require symbols to be fresh (within 2 trading days of panel max date)
    latest_date = str(feat["trade_date"].max())
    all_dates = sorted(feat["trade_date"].unique().to_list())
    min_fresh_date = all_dates[-2] if len(all_dates) >= 2 else latest_date

    # Take each symbol's most recent row as long as it's fresh
    snap = (
        feat.filter(pl.col("trade_date") >= min_fresh_date)
        .sort(["symbol", "trade_date"])
        .group_by("symbol")
        .last()
        .filter(pl.col("score_us_v1").is_finite() & pl.col("vol_20d").is_finite())
        .sort("score_us_v1", descending=True)
    )
    if snap.is_empty():
        return latest_date, [], {"error": "empty_us_snapshot"}

    rows = snap.to_dicts()
    legs: list[TargetLeg] = []
    eff_long = config.us_long_gross * leverage_scale
    eff_short = config.us_short_gross * leverage_scale

    # Long Top-K (exclude preserve_symbols & pure bond ETFs if desired; keep high-conviction equities)
    long_picks = [
        r for r in rows
        if r["symbol"] not in config.preserve_symbols
        and r["symbol"] not in {"TLT.US", "SHY.US", "IEF.US"}
    ][: config.us_top_k]

    if long_picks and eff_long > 0:
        per_w = min(config.max_single_position_weight, eff_long / len(long_picks))
        for r in long_picks:
            ann_vol = float(r["vol_20d"]) * math.sqrt(252.0) * 100.0
            legs.append(
                TargetLeg(
                    symbol=str(r["symbol"]),
                    market="US",
                    sleeve="us_v1_long",
                    side="LONG",
                    target_weight=round(per_w, 5),
                    score=round(float(r["score_us_v1"]), 4),
                    close=round(float(r["close"]), 4),
                    ann_vol_pct=round(ann_vol, 1),
                    reason=(
                        f"US四维共振多头(score={r['score_us_v1']:+.3f}, mom120={r['f_mom_120d']*100:+.1f}%, "
                        f"sh60={r['f_sharpe_60d']:+.2f}, on_id3={r['f_on_id_3d']*100:+.2f}%)"
                    ),
                )
            )

    # Smart Short Bottom-K using Dedicated Breakdown Score (`score_us_short`: residual bleed + 60d DD + EMA20 slope + down-vol)
    long_sym_set = {r["symbol"] for r in long_picks}
    short_pool = [
        r
        for r in rows
        if r["symbol"] not in config.preserve_symbols
        and r["symbol"] not in long_sym_set
        and r["symbol"] not in US_NON_SHORTABLE_HINTS
        and r["symbol"] not in {"SPY.US", "QQQ.US", "DIA.US", "IWM.US", "TLT.US", "GLD.US"}
        and r.get("score_us_short") is not None
        and math.isfinite(float(r["score_us_short"]))
        and float(r["vol_20d"]) * math.sqrt(252.0) <= config.us_short_max_ann_vol
        and float(r["close"]) < float(r["ema50"])
    ]
    short_pool.sort(key=lambda r: float(r["score_us_short"]))
    short_picks = short_pool[: config.us_short_k]

    if short_picks and eff_short > 0:
        per_sw = min(config.max_single_position_weight, eff_short / len(short_picks))
        for r in short_picks:
            ann_vol = float(r["vol_20d"]) * math.sqrt(252.0) * 100.0
            legs.append(
                TargetLeg(
                    symbol=str(r["symbol"]),
                    market="US",
                    sleeve="us_v1_smart_short",
                    side="SHORT",
                    target_weight=round(-per_sw, 5),
                    score=round(float(r["score_us_short"]), 4),
                    close=round(float(r["close"]), 4),
                    ann_vol_pct=round(ann_vol, 1),
                    reason=(
                        f"US专用破位空头(short_sc={r['score_us_short']:+.3f}, <EMA50, "
                        f"dd60={r['f_dd_high60']*100:+.1f}%, vol={ann_vol:.0f}%)"
                    ),
                )
            )

    diag = {
        "us_universe_scored": snap.height,
        "us_long_count": len(long_picks),
        "us_short_count": len(short_picks),
        "us_long_gross": round(sum(l.target_weight for l in legs if l.target_weight > 0), 4),
        "us_short_gross": round(sum(-l.target_weight for l in legs if l.target_weight < 0), 4),
    }
    return latest_date, legs, diag


def compute_hk_alpha_targets(
    store: MarketDataStore,
    config: AlphaCampaignConfig,
    *,
    leverage_scale: float = 1.0,
    as_of_date: str | None = None,
    live_soxx_quote: dict[str, Any] | None = None,
) -> tuple[str, list[TargetLeg], dict[str, Any]]:
    """Compute HK_Core (4-pillar trend+Southbound) + HK_Semi2x_LeadLag (7709.HK/7747.HK) target legs."""
    panel = load_market_daily_panel(store, "HK", min_rows=130, as_of_date=as_of_date)
    if panel.is_empty():
        return "", [], {"error": "no_hk_daily_data"}

    feat = build_alpha_features(panel, bench_ret_df=_load_benchmark_returns(store, "HSI.HK", "Asia/Hong_Kong"))
    latest_date = str(feat["trade_date"].max())
    all_dates = sorted(feat["trade_date"].unique().to_list())
    min_fresh_date = all_dates[-2] if len(all_dates) >= 2 else latest_date

    snap = (
        feat.filter(pl.col("trade_date") >= min_fresh_date)
        .sort(["symbol", "trade_date"])
        .group_by("symbol")
        .last()
        .filter(pl.col("score_hk_core").is_finite() & pl.col("vol_20d").is_finite())
        .sort("score_hk_core", descending=True)
    )
    rows = snap.to_dicts()
    legs: list[TargetLeg] = []

    # 1. HK Core: top-K above EMA50 (excluding 7709/7747 handled by dedicated lead-lag sleeve)
    eff_hk = config.hk_core_gross * leverage_scale
    hk_picks = [
        r
        for r in rows
        if r["symbol"] not in config.preserve_symbols
        and r["symbol"] not in {"7709.HK", "7747.HK"}
        and float(r["close"]) >= float(r["ema50"])
    ][: config.hk_core_top_k]

    if hk_picks and eff_hk > 0:
        per_w = min(config.max_single_position_weight, eff_hk / len(hk_picks))
        for r in hk_picks:
            ann_vol = float(r["vol_20d"]) * math.sqrt(252.0) * 100.0
            legs.append(
                TargetLeg(
                    symbol=str(r["symbol"]),
                    market="HK",
                    sleeve="hk_core",
                    side="LONG",
                    target_weight=round(per_w, 5),
                    score=round(float(r["score_hk_core"]), 4),
                    close=round(float(r["close"]), 4),
                    ann_vol_pct=round(ann_vol, 1),
                    reason=(
                        f"HK四维趋势动量(score={r['score_hk_core']:+.3f}, "
                        f"hi120={r['f_high120_prox']*100:.1f}%, id20={r['f_id_ret_20d']*100:+.1f}%)"
                    ),
                )
            )

    # 2. HK Semi 2x Lead-Lag (stamp-duty-free 7709.HK & 7747.HK driven by US SOXX.US + EMA5/EMA15)
    soxx_df = store.load_bars_df("SOXX.US", Period.DAY, adjust=AdjustMode.FORWARD)
    soxx_r1, soxx_r3 = 0.0, 0.0
    soxx_dt = ""
    soxx_dt8 = ""
    soxx_closes: list[float] = []
    if soxx_df.height >= 5:
        sdf = soxx_df.sort("timestamp").with_columns(
            pl.col("timestamp").dt.convert_time_zone("America/New_York").dt.strftime("%Y%m%d").alias("_ny_date")
        )
        if as_of_date:
            cutoff8 = as_of_date.replace("-", "").strip()[:8]
            sdf = sdf.filter(pl.col("_ny_date") <= cutoff8)
        if sdf.height >= 4:
            soxx_closes = [float(x) for x in sdf["close"].to_list()]
            soxx_r1 = soxx_closes[-1] / soxx_closes[-2] - 1.0
            soxx_r3 = soxx_closes[-1] / soxx_closes[-4] - 1.0
            soxx_dt8 = str(sdf["_ny_date"][-1])
            soxx_dt = f"{soxx_dt8[:4]}-{soxx_dt8[4:6]}-{soxx_dt8[6:8]}"

    # Override with live overnight SOXX quote (0 history quota) when available & newer than Parquet
    used_live_soxx = False
    if live_soxx_quote:
        live_last = float(live_soxx_quote.get("last_done") or 0.0)
        live_prev = float(live_soxx_quote.get("prev_close") or 0.0)
        live_dt8 = str(live_soxx_quote.get("trade_date") or "").replace("-", "").strip()[:8]
        if live_last > 0 and live_prev > 0 and (not soxx_dt8 or not live_dt8 or live_dt8 >= soxx_dt8):
            soxx_r1 = live_last / live_prev - 1.0
            if live_dt8 and live_dt8 > soxx_dt8 and len(soxx_closes) >= 3:
                soxx_r3 = live_last / soxx_closes[-3] - 1.0
            elif len(soxx_closes) >= 4:
                soxx_r3 = live_last / soxx_closes[-4] - 1.0
            if live_dt8:
                soxx_dt8 = live_dt8
                soxx_dt = f"{live_dt8[:4]}-{live_dt8[4:6]}-{live_dt8[6:8]}"
            used_live_soxx = True

    # Freshness guard: US SOXX bar must be at least as fresh as HK panel date (prevents stale-signal misfires)
    soxx_is_fresh = bool(soxx_dt8) and (soxx_dt8 >= latest_date or used_live_soxx)
    us_semi_bull = soxx_is_fresh and ((soxx_r3 > 0.015) or (soxx_r1 > 0.012))
    # Hard overnight crash circuit breaker: never buy 2x HK semi ETFs after a severe US SOXX sell-off
    us_semi_crash = (not soxx_is_fresh) or (soxx_r1 <= -0.02) or (soxx_r3 <= -0.03)
    eff_semi = config.hk_semi2x_gross * leverage_scale
    semi_signals: dict[str, dict[str, Any]] = {}
    semi_candidates: list[tuple[str, float, float, float, str]] = []

    for sym in ("7709.HK", "7747.HK"):
        df = store.load_bars_df(sym, Period.DAY, adjust=AdjustMode.FORWARD)
        if df.height < 25:
            continue
        df = df.sort("timestamp")
        if as_of_date:
            cutoff8 = as_of_date.replace("-", "").strip()[:8]
            df = df.filter(pl.col("timestamp").dt.convert_time_zone("Asia/Hong_Kong").dt.strftime("%Y%m%d") <= cutoff8)
        if df.height < 20:
            continue
        df = df.with_columns(
            pl.col("close").ewm_mean(span=5, adjust=False).alias("ema5"),
            pl.col("close").ewm_mean(span=15, adjust=False).alias("ema15"),
            (pl.col("close") / pl.col("close").shift(1) - 1.0).rolling_std(20).alias("vol20"),
        )
        last = df.tail(1).to_dicts()[0]
        c_px = float(last["close"])
        e5 = float(last["ema5"])
        e15 = float(last["ema15"])
        ann_v = float(last["vol20"] or 0.05) * math.sqrt(252.0) * 100.0
        uptrend = e5 > e15 and c_px > e15
        if us_semi_crash:
            mult = 0.0
        elif uptrend and us_semi_bull:
            mult = 1.0
        elif uptrend:
            mult = 0.5
        else:
            mult = 0.0
        semi_signals[sym] = {
            "close": round(c_px, 3),
            "ema5": round(e5, 3),
            "ema15": round(e15, 3),
            "uptrend": uptrend,
            "us_semi_bull": us_semi_bull,
            "us_semi_crash": us_semi_crash,
            "soxx_fresh": soxx_is_fresh,
            "used_live_soxx": used_live_soxx,
            "weight_mult": mult,
        }
        if mult > 0 and eff_semi > 0:
            w_leg = min(config.max_single_position_weight, (eff_semi / 2.0) * mult)
            semi_candidates.append(
                (
                    sym,
                    w_leg,
                    c_px,
                    ann_v,
                    f"美股半导体领先联动(SOXX 3d={soxx_r3*100:+.1f}%/1d={soxx_r1*100:+.1f}%) + EMA5({e5:.2f})>EMA15({e15:.2f})免印花税",
                )
            )

    for sym, w_leg, c_px, ann_v, reason in semi_candidates:
        legs.append(
            TargetLeg(
                symbol=sym,
                market="HK",
                sleeve="hk_semi2x_leadlag",
                side="LONG",
                target_weight=round(w_leg, 5),
                score=1.0 if us_semi_bull else 0.5,
                close=round(c_px, 4),
                ann_vol_pct=round(ann_v, 1),
                reason=reason,
            )
        )

    diag = {
        "hk_universe_scored": snap.height,
        "hk_core_count": len(hk_picks),
        "soxx_date": soxx_dt,
        "soxx_ret_1d_pct": round(soxx_r1 * 100.0, 2),
        "soxx_ret_3d_pct": round(soxx_r3 * 100.0, 2),
        "hk_semi2x": semi_signals,
    }
    return latest_date, legs, diag


def build_alpha_plan(
    store: MarketDataStore,
    config: AlphaCampaignConfig | None = None,
    *,
    current_drawdown_pct: float = 0.0,
    as_of_date: str | None = None,
    catalysts_path: Path | None = None,
    live_soxx_quote: dict[str, Any] | None = None,
) -> AlphaPlan:
    """Build unified US + HK target portfolio plan with drawdown-brake scaling and event/news catalyst overlay."""
    cfg = config or AlphaCampaignConfig()
    if current_drawdown_pct >= cfg.hard_kill_drawdown_pct:
        lev_scale = 0.0
    elif current_drawdown_pct >= cfg.drawdown_brake_pct:
        lev_scale = cfg.drawdown_brake_scale
    else:
        lev_scale = 1.0

    us_dt, us_legs, us_diag = compute_us_alpha_targets(
        store, cfg, leverage_scale=lev_scale, as_of_date=as_of_date
    )
    hk_dt, hk_legs, hk_diag = compute_hk_alpha_targets(
        store,
        cfg,
        leverage_scale=lev_scale,
        as_of_date=as_of_date,
        live_soxx_quote=live_soxx_quote,
    )

    # Apply News / Research Event Overlay (vetoes + bounded directional catalyst sleeve)
    eff_cat_path = catalysts_path if catalysts_path is not None else (store.data_dir / "alpha_campaign_catalysts.json")
    active_catalysts = load_active_catalysts(eff_cat_path, as_of_iso_date=as_of_date)
    veto_long = {c.symbol for c in active_catalysts if c.direction == "VETO_LONG"}
    veto_short = {c.symbol for c in active_catalysts if c.direction == "VETO_SHORT"}

    quant_legs: list[TargetLeg] = []
    vetoed_applied: list[str] = []
    for leg in us_legs + hk_legs:
        if leg.target_weight > 0 and leg.symbol in veto_long:
            vetoed_applied.append(f"VETO_LONG:{leg.symbol}")
            continue
        if leg.target_weight < 0 and leg.symbol in veto_short:
            vetoed_applied.append(f"VETO_SHORT:{leg.symbol}")
            continue
        quant_legs.append(leg)

    cat_legs: list[TargetLeg] = []
    if lev_scale > 0:
        raw_cat_entries = [c for c in active_catalysts if c.direction in {"LONG", "SHORT"} and c.weight > 0]
        raw_cat_gross = sum(min(cfg.max_catalyst_single_weight, c.weight) for c in raw_cat_entries)
        cat_cap_scale = (
            min(1.0, cfg.max_catalyst_total_gross / raw_cat_gross) if raw_cat_gross > 0 else 1.0
        )
        for c in raw_cat_entries:
            if c.symbol in cfg.preserve_symbols:
                continue
            mkt = "HK" if c.symbol.endswith(".HK") else "US"
            if mkt == "HK" and c.direction == "SHORT":
                continue  # HK paper does not support shorting
            eff_w = min(cfg.max_catalyst_single_weight, c.weight) * cat_cap_scale * lev_scale
            signed_w = eff_w if c.direction == "LONG" else -eff_w
            # Best-effort latest close from local store (live rebalancer uses live quote_ctx anyway)
            close_px = 0.0
            try:
                bdf = store.load_bars_df(c.symbol, Period.DAY, adjust=AdjustMode.FORWARD)
                if not bdf.is_empty():
                    close_px = float(bdf.sort("timestamp")["close"][-1])
            except Exception:
                pass
            cat_legs.append(
                TargetLeg(
                    symbol=c.symbol,
                    market=mkt,
                    sleeve="event_catalyst",
                    side=c.direction,
                    target_weight=round(signed_w, 5),
                    score=1.0 if c.direction == "LONG" else -1.0,
                    close=round(close_px, 4),
                    ann_vol_pct=0.0,
                    reason=f"[消息面/{c.theme}] {c.thesis} (至 {c.expires_at or '长期'})",
                )
            )

    all_legs = quant_legs + cat_legs
    # Enforce hard portfolio-wide gross leverage cap
    gross = sum(abs(l.target_weight) for l in all_legs)
    if gross > cfg.max_total_gross_leverage and gross > 0:
        shrink = cfg.max_total_gross_leverage / gross
        all_legs = [
            TargetLeg(
                symbol=l.symbol,
                market=l.market,
                sleeve=l.sleeve,
                side=l.side,
                target_weight=round(l.target_weight * shrink, 5),
                score=l.score,
                close=l.close,
                ann_vol_pct=l.ann_vol_pct,
                reason=l.reason,
            )
            for l in all_legs
        ]

    total_long = sum(l.target_weight for l in all_legs if l.target_weight > 0)
    total_short = sum(-l.target_weight for l in all_legs if l.target_weight < 0)

    return AlphaPlan(
        as_of_utc=datetime.now(timezone.utc).isoformat(),
        us_as_of_date=us_dt,
        hk_as_of_date=hk_dt,
        leverage_scale=lev_scale,
        legs=all_legs,
        diagnostics={
            **us_diag,
            **hk_diag,
            "active_catalysts": len(active_catalysts),
            "catalyst_legs": len(cat_legs),
            "catalyst_vetoes": vetoed_applied,
            "total_long_gross": round(total_long, 4),
            "total_short_gross": round(total_short, 4),
            "total_gross_leverage": round(total_long + total_short, 4),
            "net_exposure": round(total_long - total_short, 4),
            "drawdown_pct": round(current_drawdown_pct * 100.0, 2),
        },
    )


def run_rolling_factor_audit(
    store: MarketDataStore,
    *,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Re-evaluate our factor library on rolling recent OOS windows to monitor IC health & new candidates."""
    audit: dict[str, Any] = {
        "ran_at_utc": datetime.now(timezone.utc).isoformat(),
        "markets": {},
    }
    split_cfg = SplitConfig(
        train_start="20190101", train_end="20231231",
        valid_start="20240101", valid_end="20250630",
        test_start="20250701", test_end="20261231",
    )
    for mkt, cost_bps, horizon in [("US", 8.0, 3), ("HK", 18.0, 5)]:
        panel = load_market_daily_panel(store, mkt, min_rows=180)
        if panel.is_empty():
            continue
        bench_sym, tz_name = ("SPY.US", "America/New_York") if mkt == "US" else ("HSI.HK", "Asia/Hong_Kong")
        feat = build_alpha_features(panel, bench_ret_df=_load_benchmark_returns(store, bench_sym, tz_name)).with_columns(
            (pl.col("open").shift(-(horizon + 1)).over("symbol") / pl.col("open").shift(-1).over("symbol") - 1.0).alias("fwd_ret")
        )
        candidates = [
            "f_mom_120d", "f_idio_mom_60d", "f_trend_pb_60_5", "f_fip_60d", "f_on_id_3d",
            "f_sharpe_60d", "f_idio_sharpe_60d",
            "f_idio_sharpe_20d", "f_idio_mom_20d", "f_high120_prox", "f_id_ret_20d",
            "score_us_v1" if mkt == "US" else "score_hk_core",
        ]
        fw = FactorFirewall(
            FactorFirewallConfig(
                min_train_abs_ic=0.006,
                min_valid_abs_ic=0.008,
                min_test_abs_ic=0.010,
                min_train_t_stat=0.8,
                min_valid_icir=0.04,
                min_monotonicity=0.1,
                max_pairwise_corr=0.75,
                require_same_sign_all_splits=True,
            )
        )
        rows: list[dict[str, Any]] = []
        for fc in candidates:
            rep = evaluate_cross_sectional_factor(
                feat,
                name=fc,
                hypothesis=f"rolling_audit:{mkt}:{fc}",
                factor_col=fc,
                fwd_ret_col="fwd_ret",
                horizon=horizon,
                rebalance_freq=horizon,
                top_k=6,
                cost_bps_one_way=cost_bps,
                min_cross_section=15,
                split_cfg=split_cfg,
                fixed_direction=1,
            )
            fdf = feat.select("trade_date", "symbol", pl.col(fc).cast(pl.Float64).alias("factor_val"))
            passed = fw.submit(rep, fdf, allow_replace=True)
            tr, va, te = rep.splits["train"], rep.splits["valid"], rep.splits["test"]
            rows.append(
                {
                    "factor": fc,
                    "train_ic": round(tr.mean_rank_ic, 4),
                    "valid_ic": round(va.mean_rank_ic, 4),
                    "recent_oos_ic": round(te.mean_rank_ic, 4),
                    "recent_oos_icir": round(te.rank_icir, 3),
                    "recent_q5_ann_pct": te.q5_ann_ret_pct,
                    "recent_ls_sharpe": te.ls_sharpe,
                    "passed_firewall": passed,
                }
            )
        rows.sort(key=lambda x: x["recent_oos_icir"], reverse=True)
        audit["markets"][mkt] = {
            "latest_date": str(feat["trade_date"].max()),
            "symbols": int(feat["symbol"].n_unique()),
            "factors": rows,
        }

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(report_path)
    return audit
