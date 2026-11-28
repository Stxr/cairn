"""Offline factor scoring services for Shenwan L1 Sector Rotation & Cross-Asset ETF Rotation.

Provides deterministic, zero-network scoring snapshots over local `~/.cairn/data/macro/` archives
for CLI (`cairn factor sectors` / `cairn factor etf`), Web, or Feishu consumption.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import polars as pl

from cairn.data.tushare import MacroDataStore
from cairn.research.factor_lab import cs_zscore, ts_zscore
from cairn.strategy.builtins.cross_asset_rotation import (
    DEFAULT_SAFE_HAVEN_SYMBOL,
    calc_r2_slope,
    calc_realized_vol,
)

DEFAULT_CROSS_ASSET_ETFS: list[tuple[str, str]] = [
    ("510300.SH", "沪深300ETF"),
    ("510050.SH", "上证50ETF"),
    ("510500.SH", "中证500ETF"),
    ("512100.SH", "中证1000ETF"),
    ("159915.SZ", "创业板ETF"),
    ("510880.SH", "红利ETF"),
    ("518880.SH", "黄金ETF"),
    ("511010.SH", "国债ETF"),
    ("513100.SH", "纳指ETF"),
    ("513050.SH", "中概互联ETF"),
]


@dataclass(frozen=True)
class SectorScoreRow:
    rank: int
    symbol: str
    name: str
    score: float
    close: float
    above_ma60: bool
    mom60_pct: float
    implied_eps_g60_pct: float | None
    crowd_z240: float
    crowd_z60: float
    pe: float | None
    pb: float | None
    signal_tag: str  # "景气未拥挤" | "中性观察" | "过热避雷"


@dataclass(frozen=True)
class SectorRotationSnapshot:
    as_of_date: str
    total_sectors: int
    top_n: int
    top_sectors: list[SectorScoreRow]
    bottom_sectors: list[SectorScoreRow]
    all_sectors: list[SectorScoreRow]

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "total_sectors": self.total_sectors,
            "top_n": self.top_n,
            "top_sectors": [r.__dict__ for r in self.top_sectors],
            "bottom_sectors": [r.__dict__ for r in self.bottom_sectors],
            "all_sectors": [r.__dict__ for r in self.all_sectors],
        }


@dataclass(frozen=True)
class CrossAssetScoreRow:
    rank: int
    symbol: str
    name: str
    score: float
    target_weight_pct: float
    close: float
    ma60: float | None
    above_ma60: bool
    r2_slope_25d: float
    prem_z60: float | None
    vol_20d_pct: float | None
    status_note: str


@dataclass(frozen=True)
class CrossAssetSnapshot:
    as_of_date: str
    top_k: int
    safe_haven_symbol: str
    target_allocations: dict[str, float] = field(default_factory=dict)
    rows: list[CrossAssetScoreRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "top_k": self.top_k,
            "safe_haven_symbol": self.safe_haven_symbol,
            "target_allocations": self.target_allocations,
            "rows": [r.__dict__ for r in self.rows],
        }


def score_shenwan_l1_sectors(
    macro_store: MacroDataStore,
    *,
    as_of_date: str | None = None,
    top_n: int = 5,
) -> SectorRotationSnapshot:
    """Compute the 11-year validated 3-factor orthogonal Shenwan L1 sector ranking (`sw31_comp3`).

    Composite pillars (equal-weighted cross-sectional Z-scores):
    1. `h_uncrowded_mom60`  = CS_Z(mom60) - CS_Z(crowd_z240)
    2. `h_eps_minus_crowd`  = CS_Z(d_ln(close) - d_ln(PE), 60d) - CS_Z(crowd_z240)
    3. `h_longmom_decrowd`  = CS_Z(mom_240_20) - CS_Z(crowd_z60)
    """
    sw_dir = macro_store.root / "sw_daily"
    pqs = sorted(sw_dir.glob("*.parquet")) if sw_dir.exists() else []
    if len(pqs) < 5:
        raise ValueError(
            f"本地申万一级行业数据不足（路径 {sw_dir} 找到 {len(pqs)} 个文件），请先同步 sw_daily 数据。"
        )

    # Load Chinese industry names if available
    name_map: dict[str, str] = {}
    cls_df = macro_store.read_table("meta", "sw_l1_classify")
    if cls_df is not None and not cls_df.is_empty():
        for r in cls_df.iter_rows(named=True):
            code = str(r.get("index_code") or "").strip().upper()
            nm = str(r.get("industry_name") or "").strip()
            if code and nm:
                name_map[code] = nm

    dfs = []
    for p in pqs:
        raw = pl.read_parquet(p)
        if raw.is_empty():
            continue
        dfs.append(
            raw.select(
                pl.col("ts_code").cast(pl.String).str.to_uppercase().alias("symbol"),
                pl.col("trade_date").cast(pl.String),
                pl.col("close").cast(pl.Float64),
                pl.col("amount").cast(pl.Float64),
                pl.col("pe").cast(pl.Float64),
                pl.col("pb").cast(pl.Float64),
            )
        )

    panel = (
        pl.concat(dfs)
        .unique(subset=["symbol", "trade_date"], keep="last")
        .sort(["symbol", "trade_date"])
    )
    if as_of_date:
        clean_d = as_of_date.replace("-", "").strip()[:8]
        panel = panel.filter(pl.col("trade_date") <= clean_d)
    if panel.is_empty():
        raise ValueError(f"在指定截止日期 {as_of_date} 之前没有可用的申万行业数据。")

    mkt = panel.group_by("trade_date").agg(pl.col("amount").sum().alias("mkt_amount"))
    panel = panel.join(mkt, on="trade_date", how="left").sort(["symbol", "trade_date"])

    log_c = pl.when(pl.col("close") > 0).then(pl.col("close").log()).otherwise(None)
    log_pe = pl.when(pl.col("pe") > 0).then(pl.col("pe").log()).otherwise(None)

    panel = (
        panel.with_columns(
            (pl.col("amount") / (pl.col("mkt_amount") + 1e-9)).alias("amt_share"),
            pl.col("close").rolling_mean(60).over("symbol").alias("ma60"),
            (pl.col("close") / pl.col("close").shift(60).over("symbol") - 1.0).alias("mom60"),
            (pl.col("close").shift(20).over("symbol") / pl.col("close").shift(240).over("symbol") - 1.0).alias("mom_240_20"),
            ((log_c - log_c.shift(60).over("symbol")) - (log_pe - log_pe.shift(60).over("symbol"))).alias("eps_g60"),
        )
        .with_columns(
            ts_zscore(pl.col("amt_share").rolling_mean(10).over("symbol"), 240, group_col="symbol").alias("crowd_z240"),
            ts_zscore(pl.col("amt_share").rolling_mean(5).over("symbol"), 60, group_col="symbol").alias("crowd_z60"),
        )
        .with_columns(
            (cs_zscore(pl.col("mom60")) - cs_zscore(pl.col("crowd_z240"))).alias("h1"),
            (cs_zscore(pl.col("eps_g60")) - cs_zscore(pl.col("crowd_z240"))).alias("h2"),
            (cs_zscore(pl.col("mom_240_20")) - cs_zscore(pl.col("crowd_z60"))).alias("h3"),
        )
        .with_columns(
            ((cs_zscore(pl.col("h1")) + cs_zscore(pl.col("h2")) + cs_zscore(pl.col("h3"))) / 3.0).alias("sw31_comp3")
        )
    )

    latest_date = str(panel["trade_date"].max())
    snap_df = (
        panel.filter((pl.col("trade_date") == latest_date) & pl.col("sw31_comp3").is_finite())
        .sort("sw31_comp3", descending=True)
    )
    if snap_df.is_empty():
        raise ValueError(f"日期 {latest_date} 样本长度不足（需至少 240 个交易日历史以计算 240 日拥挤度与动量）。")

    n_total = snap_df.height
    eff_top = max(1, min(top_n, n_total))
    rows: list[SectorScoreRow] = []
    for idx, r in enumerate(snap_df.iter_rows(named=True), start=1):
        sym = str(r["symbol"])
        tag = "景气未拥挤" if idx <= eff_top else ("过热避雷" if idx > n_total - eff_top else "中性观察")
        eps_v = r["eps_g60"]
        pe_v = r["pe"]
        pb_v = r["pb"]
        ma60_v = r["ma60"]
        rows.append(
            SectorScoreRow(
                rank=idx,
                symbol=sym,
                name=name_map.get(sym, sym),
                score=round(float(r["sw31_comp3"]), 3),
                close=round(float(r["close"]), 2),
                above_ma60=bool(ma60_v is not None and float(r["close"]) >= float(ma60_v)),
                mom60_pct=round(float(r["mom60"] or 0.0) * 100.0, 2),
                implied_eps_g60_pct=(round((math.exp(float(eps_v)) - 1.0) * 100.0, 2) if eps_v is not None and math.isfinite(float(eps_v)) else None),
                crowd_z240=round(float(r["crowd_z240"] or 0.0), 2),
                crowd_z60=round(float(r["crowd_z60"] or 0.0), 2),
                pe=(round(float(pe_v), 2) if pe_v is not None and math.isfinite(float(pe_v)) else None),
                pb=(round(float(pb_v), 2) if pb_v is not None and math.isfinite(float(pb_v)) else None),
                signal_tag=tag,
            )
        )

    iso_date = f"{latest_date[:4]}-{latest_date[4:6]}-{latest_date[6:8]}" if len(latest_date) == 8 else latest_date
    return SectorRotationSnapshot(
        as_of_date=iso_date,
        total_sectors=n_total,
        top_n=eff_top,
        top_sectors=rows[:eff_top],
        bottom_sectors=list(reversed(rows[-eff_top:])),
        all_sectors=rows,
    )


def score_cross_asset_etfs(
    macro_store: MacroDataStore,
    *,
    symbols: list[tuple[str, str]] | None = None,
    as_of_date: str | None = None,
    top_k: int = 2,
    slope_window: int = 25,
    trend_ma_period: int = 60,
    prem_penalty: float = 0.30,
    inv_vol_weight: bool = True,
    safe_haven_symbol: str = DEFAULT_SAFE_HAVEN_SYMBOL,
) -> CrossAssetSnapshot:
    """Score flagship cross-asset ETFs via R2_AntiPrem + MA60 Safe Haven + Inverse-Vol weighting."""
    pool = symbols or DEFAULT_CROSS_ASSET_ETFS
    sym_codes = [s.upper() for s, _ in pool]
    name_by_sym = {s.upper(): nm for s, nm in pool}
    safe_haven = safe_haven_symbol.upper().strip()

    prem_all = macro_store.get_etf_premium_map(sym_codes)
    clean_cutoff = as_of_date.replace("-", "").strip()[:8] if as_of_date else None

    stats: dict[str, dict[str, Any]] = {}
    latest_dates: list[str] = []

    for sym in sym_codes:
        bars = macro_store.load_etf_adjusted_day_bars(sym, forward_adjust=True)
        if clean_cutoff:
            bars = [b for b in bars if b.timestamp.strftime("%Y%m%d") <= clean_cutoff]
        if len(bars) < max(slope_window, trend_ma_period, 21):
            continue
        closes = [b.close for b in bars]
        r2s = calc_r2_slope(closes, slope_window)
        if r2s is None:
            continue
        ma60 = (sum(closes[-trend_ma_period:]) / trend_ma_period) if trend_ma_period > 0 else None
        vol20 = calc_realized_vol(closes, 20)
        last_d8 = bars[-1].timestamp.strftime("%Y%m%d")
        last_iso = f"{last_d8[:4]}-{last_d8[4:6]}-{last_d8[6:8]}"
        latest_dates.append(last_iso)

        # Point-in-time 5d-mean / 60d Z-score of ETF premium
        prem_z: float | None = None
        pmap = prem_all.get(sym)
        if pmap:
            p_vals = [v for k, v in sorted(pmap.items()) if k <= last_iso]
            if len(p_vals) >= 15:
                win = p_vals[-60:]
                cur_avg = sum(win[-5:]) / min(5, len(win))
                mu = sum(win) / len(win)
                var = sum((x - mu) ** 2 for x in win) / max(1, len(win) - 1)
                sd = math.sqrt(max(0.0, var))
                prem_z = max(-4.0, min(4.0, (cur_avg - mu) / sd)) if sd > 1e-9 else 0.0

        stats[sym] = {
            "close": closes[-1],
            "ma60": ma60,
            "above_ma60": bool(ma60 is None or closes[-1] >= ma60),
            "r2_slope": r2s,
            "prem_z60": prem_z,
            "vol_20d": vol20,
        }

    if len(stats) < 2:
        raise ValueError("本地跨资产 ETF 数据不足（至少需要 2 只具有 60 日以上历史的 ETF）。")

    def _zmap(m: dict[str, float]) -> dict[str, float]:
        if len(m) < 2:
            return {k: 0.0 for k in m}
        vals = list(m.values())
        mu = sum(vals) / len(vals)
        sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
        if sd <= 1e-12:
            return {k: 0.0 for k in m}
        return {k: max(-3.0, min(3.0, (v - mu) / sd)) for k, v in m.items()}

    z_r2 = _zmap({k: v["r2_slope"] for k, v in stats.items()})
    prem_pos = {k: max(0.0, v["prem_z60"]) for k, v in stats.items() if v["prem_z60"] is not None}
    z_prem = _zmap(prem_pos) if (prem_penalty > 0 and len(prem_pos) >= 2) else {}

    scores = {k: z_r2[k] - prem_penalty * z_prem.get(k, 0.0) for k in stats}
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)

    # Target weights with MA60 -> safe haven gate + inverse-vol weighting
    raw_w: dict[str, float] = {}
    notes_by_sym: dict[str, list[str]] = {}
    for rk, (sym, _) in enumerate(ranked[: min(top_k, len(ranked))], start=1):
        st = stats[sym]
        passed_gate = st["above_ma60"] if trend_ma_period > 0 else (st["r2_slope"] > 0.0)
        if passed_gate:
            tgt = sym
            notes_by_sym.setdefault(tgt, []).append(f"入选 Top-{rk}")
        elif safe_haven in stats:
            tgt = safe_haven
            notes_by_sym.setdefault(sym, []).append(f"跌破MA{trend_ma_period}→切国债")
            notes_by_sym.setdefault(tgt, []).append(f"承接{sym}避险")
        else:
            notes_by_sym.setdefault(sym, []).append(f"跌破MA{trend_ma_period}→留现金")
            continue
        v = stats[tgt]["vol_20d"]
        unit_w = (1.0 / v) if (inv_vol_weight and v is not None and v > 1e-4) else 1.0
        raw_w[tgt] = raw_w.get(tgt, 0.0) + unit_w

    tot_w = sum(raw_w.values())
    target_allocs = {k: round(v / tot_w * 100.0, 1) for k, v in raw_w.items()} if tot_w > 0 else {}

    rows: list[CrossAssetScoreRow] = []
    for idx, (sym, sc) in enumerate(ranked, start=1):
        st = stats[sym]
        w_pct = target_allocs.get(sym, 0.0)
        note = "；".join(notes_by_sym.get(sym, [])) or ("观察" if w_pct == 0 else "持仓")
        rows.append(
            CrossAssetScoreRow(
                rank=idx,
                symbol=sym,
                name=name_by_sym.get(sym, sym),
                score=round(sc, 3),
                target_weight_pct=w_pct,
                close=round(st["close"], 4),
                ma60=(round(st["ma60"], 4) if st["ma60"] is not None else None),
                above_ma60=st["above_ma60"],
                r2_slope_25d=round(st["r2_slope"], 4),
                prem_z60=(round(st["prem_z60"], 2) if st["prem_z60"] is not None else None),
                vol_20d_pct=(round(st["vol_20d"] * 100.0, 2) if st["vol_20d"] is not None else None),
                status_note=note,
            )
        )

    as_of = max(latest_dates) if latest_dates else ""
    return CrossAssetSnapshot(
        as_of_date=as_of,
        top_k=top_k,
        safe_haven_symbol=safe_haven,
        target_allocations=target_allocs,
        rows=rows,
    )
