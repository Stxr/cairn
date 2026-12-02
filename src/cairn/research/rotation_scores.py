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

DEFAULT_US_SAFE_HAVEN_SYMBOL = "SHY.US"

DEFAULT_US_CROSS_ASSET_ETFS: list[tuple[str, str]] = [
    ("SPY.US", "标普500 ETF"),
    ("QQQ.US", "纳指100 ETF"),
    ("DIA.US", "道琼斯 ETF"),
    ("IWM.US", "罗素2000 ETF"),
    ("SOXX.US", "半导体 ETF"),
    ("GLD.US", "黄金 ETF"),
    ("EEM.US", "新兴市场 ETF"),
    ("IEF.US", "7-10年中美债 ETF"),
    ("TLT.US", "20年+长美债 ETF"),
    ("SHY.US", "1-3年短美债 ETF"),
]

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


@dataclass(frozen=True)
class UsMacroPillarStatus:
    name: str
    value: float | None
    threshold: str
    lit: bool
    note: str


@dataclass(frozen=True)
class UsMacroSnapshot:
    as_of_date: str
    target_symbol: str
    close: float | None
    ma60: float | None
    votes: int
    total_pillars: int
    target_weight_pct: float
    regime_tag: str
    breakeven10_pct: float | None
    credit_mom60_pct: float | None
    pillars: list[UsMacroPillarStatus] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "target_symbol": self.target_symbol,
            "close": self.close,
            "ma60": self.ma60,
            "votes": self.votes,
            "total_pillars": self.total_pillars,
            "target_weight_pct": self.target_weight_pct,
            "regime_tag": self.regime_tag,
            "breakeven10_pct": self.breakeven10_pct,
            "credit_mom60_pct": self.credit_mom60_pct,
            "pillars": [p.__dict__ for p in self.pillars],
        }


def score_us_macro_regime(
    macro_store: MacroDataStore,
    *,
    as_of_date: str | None = None,
    target_symbol: str = "SPY.US",
    tbr_slope_max: float = 0.50,
    dy2_shock_max: float = 0.25,
    dreal10_shock_max: float = 0.25,
    dslope_min: float = -0.15,
    trend_ma_period: int = 60,
) -> UsMacroSnapshot:
    """Compute strictly point-in-time US 5-pillar Treasury & Rate-Cycle Macro All-Weather snapshot."""
    bundle = macro_store.get_us_macro_bundle()
    tbr_map = bundle.get("tbr_slope_by_date") or {}
    dy2_map = bundle.get("dy2_60d_by_date") or {}
    dr10_map = bundle.get("dreal10_60d_by_date") or {}
    ds_map = bundle.get("dslope_10_2_60d_by_date") or {}
    be_map = bundle.get("breakeven10_by_date") or {}
    cr_map = bundle.get("credit_ratio_mom60_by_date") or {}

    if not (tbr_map or dy2_map or dr10_map or ds_map):
        raise ValueError("本地尚未同步美债宏观归档（US_TYCR / US_TRYCR / US_TBR），请先执行 `cairn factor sync-us --scopes macro,etfs`。")

    cutoff_iso: str | None = None
    if as_of_date:
        clean = as_of_date.replace("-", "").strip()[:8]
        cutoff_iso = f"{clean[:4]}-{clean[4:6]}-{clean[6:8]}" if len(clean) == 8 else as_of_date.strip()[:10]

    def _latest(m: dict[str, float]) -> tuple[str | None, float | None]:
        keys = [k for k in sorted(m.keys()) if (cutoff_iso is None or k <= cutoff_iso)]
        if not keys:
            return None, None
        return keys[-1], float(m[keys[-1]])

    d_tbr, v_tbr = _latest(tbr_map)
    d_dy2, v_dy2 = _latest(dy2_map)
    d_dr10, v_dr10 = _latest(dr10_map)
    d_ds, v_ds = _latest(ds_map)
    _, v_be = _latest(be_map)
    _, v_cr = _latest(cr_map)

    sym = target_symbol.upper().strip()
    if not sym.endswith(".US"):
        sym = f"{sym}.US"
    bars = macro_store.load_us_adj_day_bars(sym)
    if cutoff_iso and bars:
        c8 = cutoff_iso.replace("-", "")
        bars = [b for b in bars if b.timestamp.strftime("%Y%m%d") <= c8]
    close_val = round(bars[-1].close, 2) if bars else None
    ma_val = (
        round(sum(b.close for b in bars[-trend_ma_period:]) / trend_ma_period, 2)
        if (trend_ma_period > 0 and len(bars) >= trend_ma_period)
        else None
    )

    pillars: list[UsMacroPillarStatus] = []
    if tbr_map:
        lit = v_tbr is not None and v_tbr <= tbr_slope_max
        pillars.append(
            UsMacroPillarStatus(
                name="短端加息斜率 (52W-4W T-Bill)",
                value=round(v_tbr, 3) if v_tbr is not None else None,
                threshold=f"≤ {tbr_slope_max:+.2f}%",
                lit=lit,
                note="无激进加息预期" if lit else "短端陡升（加息压力）",
            )
        )
    if dy2_map:
        lit = v_dy2 is not None and v_dy2 <= dy2_shock_max
        pillars.append(
            UsMacroPillarStatus(
                name="2Y美债 60日利率冲击",
                value=round(v_dy2, 3) if v_dy2 is not None else None,
                threshold=f"≤ {dy2_shock_max:+.2f}%",
                lit=lit,
                note="短端利率温和/回落" if lit else "2Y利率急升（紧缩冲击）",
            )
        )
    if dr10_map:
        lit = v_dr10 is not None and v_dr10 <= dreal10_shock_max
        pillars.append(
            UsMacroPillarStatus(
                name="10Y TIPS 实际利率 60日冲击",
                value=round(v_dr10, 3) if v_dr10 is not None else None,
                threshold=f"≤ {dreal10_shock_max:+.2f}%",
                lit=lit,
                note="实际贴现率顺风" if lit else "实际利率飙升（杀估值）",
            )
        )
    if ds_map:
        lit = v_ds is not None and v_ds >= dslope_min
        pillars.append(
            UsMacroPillarStatus(
                name="10Y-2Y 利差 60日陡峭化",
                value=round(v_ds, 3) if v_ds is not None else None,
                threshold=f"≥ {dslope_min:+.2f}%",
                lit=lit,
                note="曲线平稳/陡峭化" if lit else "曲线快速平坦倒挂",
            )
        )
    if trend_ma_period > 0 and close_val is not None and ma_val is not None:
        lit = close_val >= ma_val
        pillars.append(
            UsMacroPillarStatus(
                name=f"{sym} 右侧趋势 (MA{trend_ma_period})",
                value=close_val,
                threshold=f"≥ {ma_val:.2f}",
                lit=lit,
                note=f"站上 MA{trend_ma_period}" if lit else f"跌破 MA{trend_ma_period}",
            )
        )

    votes = sum(1 for p in pillars if p.lit)
    total = len(pillars)
    target_w = round((votes / total) * 100.0, 1) if total > 0 else 0.0
    if votes >= max(total - 1, 1):
        regime_tag = "利率顺风（高配美股）"
    elif votes <= 1:
        regime_tag = "紧缩防御（切短债 SHY / 现金）"
    else:
        regime_tag = "中性震荡（半仓均衡）"

    avail_dates = [d for d in (d_tbr, d_dy2, d_dr10, d_ds) if d]
    as_of = max(avail_dates) if avail_dates else ""
    return UsMacroSnapshot(
        as_of_date=as_of,
        target_symbol=sym,
        close=close_val,
        ma60=ma_val,
        votes=votes,
        total_pillars=total,
        target_weight_pct=target_w,
        regime_tag=regime_tag,
        breakeven10_pct=round(v_be, 2) if v_be is not None else None,
        credit_mom60_pct=round(v_cr, 2) if v_cr is not None else None,
        pillars=pillars,
    )


def score_us_cross_asset_etfs(
    macro_store: MacroDataStore,
    *,
    symbols: list[tuple[str, str]] | None = None,
    as_of_date: str | None = None,
    top_k: int = 2,
    slope_window: int = 25,
    trend_ma_period: int = 60,
    inv_vol_weight: bool = True,
    safe_haven_symbol: str = DEFAULT_US_SAFE_HAVEN_SYMBOL,
) -> CrossAssetSnapshot:
    """Score US flagship cross-asset ETFs via R2_Slope + MA60 -> SHY Safe Haven + Inverse-Vol weighting."""
    pool = symbols or DEFAULT_US_CROSS_ASSET_ETFS
    sym_codes = [s.upper() for s, _ in pool]
    name_by_sym = {s.upper(): nm for s, nm in pool}
    safe_haven = safe_haven_symbol.upper().strip()
    clean_cutoff = as_of_date.replace("-", "").strip()[:8] if as_of_date else None

    stats: dict[str, dict[str, Any]] = {}
    latest_dates: list[str] = []
    for sym in sym_codes:
        bars = macro_store.load_us_adj_day_bars(sym)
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
        d8 = bars[-1].timestamp.strftime("%Y%m%d")
        latest_dates.append(f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}")
        stats[sym] = {
            "close": closes[-1],
            "ma60": ma60,
            "above_ma60": bool(ma60 is None or closes[-1] >= ma60),
            "r2_slope": r2s,
            "vol_20d": vol20,
        }

    if len(stats) < 2:
        raise ValueError("本地美股跨资产 ETF 归档不足（请先执行 `cairn factor sync-us --scopes etfs`）。")

    vals = [v["r2_slope"] for v in stats.values()]
    mu = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / max(1, len(vals) - 1))
    scores = {k: (max(-3.0, min(3.0, (v["r2_slope"] - mu) / sd)) if sd > 1e-12 else 0.0) for k, v in stats.items()}
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)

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
            notes_by_sym.setdefault(sym, []).append(f"跌破MA{trend_ma_period}→切短债{safe_haven}")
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
                close=round(st["close"], 2),
                ma60=(round(st["ma60"], 2) if st["ma60"] is not None else None),
                above_ma60=st["above_ma60"],
                r2_slope_25d=round(st["r2_slope"], 4),
                prem_z60=None,
                vol_20d_pct=(round(st["vol_20d"] * 100.0, 2) if st["vol_20d"] is not None else None),
                status_note=note,
            )
        )

    return CrossAssetSnapshot(
        as_of_date=max(latest_dates) if latest_dates else "",
        top_k=top_k,
        safe_haven_symbol=safe_haven,
        target_allocations=target_allocs,
        rows=rows,
    )


@dataclass(frozen=True)
class UsStockScoreRow:
    rank: int
    symbol: str
    name: str
    score: float
    close: float
    above_ma60: bool
    mom_240_20_pct: float | None
    sue_eps: float | None
    ttm_gm_pct: float | None
    intraday_ret_20d_pct: float | None
    pit_date: str | None
    signal_tag: str  # "四维共振精选" | "中性观察" | "弱势回避"


@dataclass(frozen=True)
class UsStockFactorSnapshot:
    as_of_date: str
    total_stocks: int
    top_n: int
    top_stocks: list[UsStockScoreRow]
    bottom_stocks: list[UsStockScoreRow]
    all_stocks: list[UsStockScoreRow]

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "total_stocks": self.total_stocks,
            "top_n": self.top_n,
            "top_stocks": [r.__dict__ for r in self.top_stocks],
            "bottom_stocks": [r.__dict__ for r in self.bottom_stocks],
            "all_stocks": [r.__dict__ for r in self.all_stocks],
        }


def score_us_stocks(
    macro_store: MacroDataStore,
    market_store: Any,
    *,
    as_of_date: str | None = None,
    top_n: int = 10,
) -> UsStockFactorSnapshot:
    """Compute the 9-year (2018-2026) all-year-positive 4-pillar orthogonal US stock ranking (`us_comp4_mqsi`).

    Equal-weighted cross-sectional Z-score over 4 near-orthogonal pillars (max pairwise corr < 0.05):
    1. `mom_240_20`       : 12-1m Price Momentum (`close_{t-20} / close_{t-240} - 1`)
    2. `sue_eps`          : Standardized Unexpected Earnings (`(EPS_q - EPS_{q-4}) / std_8q`, strictly PIT via `notice_date`)
    3. `ttm_gm`           : TTM Gross Margin (`4Q Gross Profit / 4Q Revenue`, strictly PIT via `notice_date`)
    4. `intraday_ret_20d` : 20d Intraday Open→Close Accumulation (`mean(close/open - 1, 20d)`)
    """
    from cairn.core.models import AdjustMode, Period

    fina_dir = macro_store.root / "us_fina_indicator"
    pqs = sorted(fina_dir.glob("*.parquet")) if fina_dir.exists() else []
    if len(pqs) < 5:
        raise ValueError(
            f"本地美股财务指标归档不足（{fina_dir} 仅找到 {len(pqs)} 个文件），请先执行 `cairn factor sync-us --scopes fina_indicator`。"
        )

    cutoff8 = as_of_date.replace("-", "").strip()[:8] if as_of_date else None
    price_parts: list[pl.DataFrame] = []
    q_parts: list[pl.DataFrame] = []
    name_map: dict[str, str] = {}

    for p in pqs:
        sym = p.stem.upper()
        if not sym.endswith(".US"):
            sym = f"{sym}.US"
        bars = market_store.load_bars(sym, Period.DAY, adjust=AdjustMode.FORWARD)
        if not bars:
            bars = macro_store.load_us_adj_day_bars(sym)
        if cutoff8:
            bars = [b for b in bars if b.timestamp.strftime("%Y%m%d") <= cutoff8]
        if len(bars) < 250:
            continue

        raw_f = pl.read_parquet(p)
        if raw_f.is_empty() or "date_type" not in raw_f.columns:
            continue
        if "security_name_abbr" in raw_f.columns:
            nm_vals = [str(v).strip() for v in raw_f["security_name_abbr"].drop_nulls().to_list() if str(v).strip()]
            if nm_vals:
                name_map[sym] = nm_vals[0]

        q_raw = (
            raw_f.filter(pl.col("date_type") == "单季报")
            .with_columns(
                pl.col("end_date").cast(pl.String).str.slice(0, 8).alias("end_date"),
                pl.col("notice_date").cast(pl.String).str.slice(0, 8).alias("pit_date"),
            )
            .filter(pl.col("pit_date").is_not_null() & (pl.col("pit_date").str.len_chars() == 8))
            .unique(subset=["end_date"], keep="last")
            .sort("end_date")
        )
        if q_raw.height < 6:
            continue

        need_cols = [c for c in ("operate_income", "gross_profit", "basic_eps") if c in q_raw.columns]
        if len(need_cols) < 3:
            continue

        q_df = (
            q_raw.select(
                pl.lit(sym).alias("symbol"),
                pl.col("pit_date"),
                pl.col("operate_income").cast(pl.Float64, strict=False),
                pl.col("gross_profit").cast(pl.Float64, strict=False),
                pl.col("basic_eps").cast(pl.Float64, strict=False),
            )
            .with_columns(
                pl.col("operate_income").rolling_sum(4).alias("ttm_rev"),
                pl.col("gross_profit").rolling_sum(4).alias("ttm_gp"),
                (pl.col("basic_eps") - pl.col("basic_eps").shift(4)).alias("_eps_d4"),
                pl.col("basic_eps").rolling_std(8, min_samples=4).alias("_eps_sd8"),
            )
            .with_columns(
                pl.when(pl.col("_eps_sd8") > 1e-6)
                .then((pl.col("_eps_d4") / pl.col("_eps_sd8")).clip(-5.0, 5.0))
                .otherwise(None)
                .alias("sue_eps"),
                pl.when(pl.col("ttm_rev") > 0)
                .then(pl.col("ttm_gp") / pl.col("ttm_rev"))
                .otherwise(None)
                .alias("ttm_gm"),
            )
            .select("symbol", "pit_date", "sue_eps", "ttm_gm")
            .unique(subset=["pit_date"], keep="last")
            .sort("pit_date")
        )
        q_parts.append(q_df)
        price_parts.append(
            pl.DataFrame(
                {
                    "symbol": [sym] * len(bars),
                    "trade_date": [b.timestamp.strftime("%Y%m%d") for b in bars],
                    "open": [float(b.open) for b in bars],
                    "close": [float(b.close) for b in bars],
                }
            )
            .unique(subset=["trade_date"], keep="last")
            .sort("trade_date")
        )

    if len(price_parts) < 5:
        raise ValueError("同时具备 250 日以上复权日线与完整单季报财务数据的美股标的不足 5 只。")

    prices = pl.concat(price_parts).sort(["symbol", "trade_date"])
    q_by_sym = pl.concat(q_parts).sort(["symbol", "pit_date"]).partition_by("symbol", as_dict=True)

    joined_parts: list[pl.DataFrame] = []
    for sym_px in prices.partition_by("symbol"):
        sym = sym_px["symbol"][0]
        q_sub = q_by_sym.get((sym,))
        if q_sub is None or q_sub.is_empty():
            continue
        j = sym_px.sort("trade_date").join_asof(
            q_sub.drop("symbol").sort("pit_date"),
            left_on="trade_date",
            right_on="pit_date",
            strategy="backward",
        )
        joined_parts.append(j)

    panel = (
        pl.concat(joined_parts)
        .sort(["symbol", "trade_date"])
        .with_columns(
            pl.col("close").rolling_mean(60).over("symbol").alias("ma60"),
            (pl.col("close").shift(20).over("symbol") / pl.col("close").shift(240).over("symbol") - 1.0).alias("mom_240_20"),
            pl.when(pl.col("open") > 0).then(pl.col("close") / pl.col("open") - 1.0).otherwise(None).alias("_intra1"),
        )
        .with_columns(
            pl.col("_intra1").rolling_mean(20, min_samples=10).over("symbol").alias("intraday_ret_20d"),
        )
        .with_columns(
            (
                (
                    cs_zscore(pl.col("mom_240_20"))
                    + cs_zscore(pl.col("sue_eps"))
                    + cs_zscore(pl.col("ttm_gm"))
                    + cs_zscore(pl.col("intraday_ret_20d"))
                )
                / 4.0
            ).alias("us_comp4_mqsi")
        )
    )

    latest_date = str(panel["trade_date"].max())
    snap_df = (
        panel.filter((pl.col("trade_date") == latest_date) & pl.col("us_comp4_mqsi").is_finite())
        .sort("us_comp4_mqsi", descending=True)
    )
    if snap_df.is_empty():
        raise ValueError(f"日期 {latest_date} 样本不足（需至少 240 个交易日历史与 8 个季度单季报）。")

    n_total = snap_df.height
    eff_top = max(1, min(top_n, n_total))
    rows: list[UsStockScoreRow] = []
    for idx, r in enumerate(snap_df.iter_rows(named=True), start=1):
        sym = str(r["symbol"])
        tag = "四维共振精选" if idx <= eff_top else ("弱势回避" if idx > n_total - eff_top else "中性观察")
        ma60_v = r["ma60"]
        m12 = r["mom_240_20"]
        sue = r["sue_eps"]
        gm = r["ttm_gm"]
        intra = r["intraday_ret_20d"]
        pd_raw = str(r["pit_date"] or "")
        pd_iso = f"{pd_raw[:4]}-{pd_raw[4:6]}-{pd_raw[6:8]}" if len(pd_raw) == 8 else (pd_raw or None)
        rows.append(
            UsStockScoreRow(
                rank=idx,
                symbol=sym,
                name=name_map.get(sym, sym[:-3]),
                score=round(float(r["us_comp4_mqsi"]), 3),
                close=round(float(r["close"]), 2),
                above_ma60=bool(ma60_v is not None and float(r["close"]) >= float(ma60_v)),
                mom_240_20_pct=round(float(m12) * 100.0, 1) if m12 is not None and math.isfinite(float(m12)) else None,
                sue_eps=round(float(sue), 2) if sue is not None and math.isfinite(float(sue)) else None,
                ttm_gm_pct=round(float(gm) * 100.0, 1) if gm is not None and math.isfinite(float(gm)) else None,
                intraday_ret_20d_pct=round(float(intra) * 100.0, 2) if intra is not None and math.isfinite(float(intra)) else None,
                pit_date=pd_iso,
                signal_tag=tag,
            )
        )

    iso_date = f"{latest_date[:4]}-{latest_date[4:6]}-{latest_date[6:8]}" if len(latest_date) == 8 else latest_date
    return UsStockFactorSnapshot(
        as_of_date=iso_date,
        total_stocks=n_total,
        top_n=eff_top,
        top_stocks=rows[:eff_top],
        bottom_stocks=list(reversed(rows[-eff_top:])),
        all_stocks=rows,
    )


# =============================================================================
# 4. Short-Term 4-Factor Cross-Sectional Scoring (US Tech & HK High-Vol)
# =============================================================================

DEFAULT_US_SHORT_TERM_EXCLUDE: frozenset[str] = frozenset(
    {
        "SPY.US", "QQQ.US", "DIA.US", "IWM.US", "SOXX.US", "TLT.US", "GLD.US",
        "ABBV.US", "AMGN.US", "BA.US", "BAC.US", "BRK.B.US", "CAT.US", "COST.US",
        "CVX.US", "DIS.US", "GE.US", "GS.US", "HD.US", "INSM.US", "JNJ.US",
        "JPM.US", "KO.US", "LLY.US", "MA.US", "MCD.US", "MRK.US", "MRNA.US",
        "PEP.US", "PG.US", "TMO.US", "UNH.US", "V.US", "WMT.US", "XOM.US",
        "DUO.US",
    }
)

DEFAULT_HK_SHORT_TERM_EXCLUDE: frozenset[str] = frozenset(
    {
        "HSI.HK", "HSCEI.HK", "HSTECH.HK",
        "2800.HK", "2822.HK", "2828.HK", "2840.HK", "3110.HK",
        "5.HK", "1.HK", "16.HK", "823.HK", "939.HK", "941.HK", "1288.HK", "1299.HK",
        "1398.HK", "1658.HK", "2318.HK", "2328.HK", "2388.HK", "2628.HK", "3328.HK",
        "3968.HK", "3988.HK", "386.HK", "857.HK", "883.HK", "1088.HK", "945.HK",
        "6681.HK",
    }
)


@dataclass(frozen=True)
class ShortTermFactorRow:
    rank: int
    symbol: str
    name: str
    score: float
    close: float
    on_minus_id_5d_pct: float
    gap_vs_id_1d_pct: float
    ret_3d_pct: float
    mom_20d_pct: float
    ann_vol_20d_pct: float
    above_ema20: bool
    signal_tag: str  # "短线强共振" | "中性观察" | "短期过热回避"


@dataclass(frozen=True)
class ShortTermFactorSnapshot:
    market: str
    as_of_date: str
    total_stocks: int
    top_n: int
    top_stocks: list[ShortTermFactorRow]
    bottom_stocks: list[ShortTermFactorRow]
    all_stocks: list[ShortTermFactorRow]

    def to_dict(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "as_of_date": self.as_of_date,
            "total_stocks": self.total_stocks,
            "top_n": self.top_n,
            "top_stocks": [r.__dict__ for r in self.top_stocks],
            "bottom_stocks": [r.__dict__ for r in self.bottom_stocks],
            "all_stocks": [r.__dict__ for r in self.all_stocks],
        }


def score_short_term_factors(
    market_store: Any,
    *,
    market: str = "US",
    symbols: list[str] | None = None,
    as_of_date: str | None = None,
    top_n: int = 10,
) -> ShortTermFactorSnapshot:
    """Compute cross-sectional 3–5d short-term 4-factor score from MarketDataStore daily bars.

    Composite (zero lookahead, rank-normalized in [-0.5, +0.5]):
      0.35 * rank(on_minus_id_5d)   # 5d overnight minus intraday log return (institutional flow vs washout)
      0.25 * rank(gap_vs_id_1d)     # today overnight minus intraday log return
      0.25 * rank(trend_pullback)   # (mom_20d_skip3 - 2 * ret_3d) / ATR14%
      0.15 * rank(-ret_3d)          # 3d short-term reversal
    """
    from cairn.core.models import AdjustMode, Period

    mkt = market.upper().strip()
    if mkt not in ("US", "HK"):
        raise ValueError(f"Unsupported short-term scoring market '{market}'; expected US or HK.")

    cutoff8 = as_of_date.replace("-", "").strip()[:8] if as_of_date else None
    name_map: dict[str, str] = {}

    if symbols:
        target_syms = [s.upper().strip() for s in symbols if s.strip()]
    else:
        exclude = DEFAULT_US_SHORT_TERM_EXCLUDE if mkt == "US" else DEFAULT_HK_SHORT_TERM_EXCLUDE
        cov_rows = market_store.state_db.list_sync_coverage()
        seen: set[str] = set()
        target_syms = []
        suffix = f".{mkt}"
        for row in cov_rows:
            sym = str(row.get("symbol", "")).upper()
            if row.get("period") != "day" or not sym.endswith(suffix):
                continue
            if sym.startswith(".") or sym in exclude or sym in seen:
                continue
            seen.add(sym)
            target_syms.append(sym)
        target_syms.sort()

    # Load friendly display names from symbol_catalog when available
    try:
        with market_store.state_db._connect() as conn:  # noqa: SLF001
            for sym_r, zh_r, en_r in conn.execute(
                "SELECT symbol, name_zh, name_en FROM symbol_catalog WHERE market = ?",
                (mkt,),
            ).fetchall():
                nm = str(zh_r or "").strip() or str(en_r or "").strip()
                if nm:
                    name_map[str(sym_r).upper()] = nm
    except Exception:
        pass

    raw_rows: list[dict[str, Any]] = []
    eps = 1e-9
    for sym in target_syms:
        df = market_store.load_bars_df(sym, Period.DAY, adjust=AdjustMode.FORWARD)
        if df.is_empty():
            continue
        df = (
            df.sort("timestamp")
            .with_columns(pl.col("timestamp").dt.strftime("%Y%m%d").alias("trade_date"))
            .unique(subset=["trade_date"], keep="last")
            .sort("trade_date")
        )
        if cutoff8:
            df = df.filter(pl.col("trade_date") <= cutoff8)
        if df.height < 25:
            continue

        tail = df.tail(30)
        dates = tail["trade_date"].to_list()
        o = tail["open"].to_list()
        h = tail["high"].to_list()
        lo = tail["low"].to_list()
        c = tail["close"].to_list()
        if len(c) < 22 or any(v is None or v <= 0 for v in (c[-1], c[-4], c[-21], o[-1])):
            continue

        on5 = sum(math.log(max(o[i], eps) / max(c[i - 1], eps)) for i in range(-5, 0))
        id5 = sum(math.log(max(c[i], eps) / max(o[i], eps)) for i in range(-5, 0))
        on_minus_id_5d = on5 - id5
        gap_vs_id_1d = math.log(max(o[-1], eps) / max(c[-2], eps)) - math.log(max(c[-1], eps) / max(o[-1], eps))
        ret_3d = c[-1] / c[-4] - 1.0
        mom_20_skip3 = c[-4] / c[-21] - 1.0
        mom_20d = c[-1] / c[-21] - 1.0
        atr14 = sum(
            max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) / max(c[i - 1], eps)
            for i in range(-14, 0)
        ) / 14.0
        trend_pullback = (mom_20_skip3 - 2.0 * ret_3d) / max(atr14, 0.005)

        rets_20 = [c[i] / max(c[i - 1], eps) - 1.0 for i in range(-20, 0)]
        mu20 = sum(rets_20) / len(rets_20)
        ann_vol_20 = math.sqrt(sum((r - mu20) ** 2 for r in rets_20) / len(rets_20)) * math.sqrt(252.0)

        # EMA20 check
        alpha = 2.0 / 21.0
        ema20 = c[0]
        for px in c[1:]:
            ema20 = alpha * px + (1.0 - alpha) * ema20

        raw_rows.append(
            {
                "symbol": sym,
                "trade_date": str(dates[-1]),
                "close": float(c[-1]),
                "on_minus_id_5d": on_minus_id_5d,
                "gap_vs_id_1d": gap_vs_id_1d,
                "trend_pullback": trend_pullback,
                "rev_3d": -ret_3d,
                "ret_3d": ret_3d,
                "mom_20d": mom_20d,
                "ann_vol_20": ann_vol_20,
                "above_ema20": bool(c[-1] >= ema20),
            }
        )

    if len(raw_rows) < 3:
        raise ValueError(f"{mkt} 市场具备 25 日以上缓存日线的短线候选标的不足 3 只，请先运行 `cairn sync`。")

    pdf = pl.DataFrame(raw_rows)

    def _rn(col: str) -> pl.Expr:
        r = pl.col(col).rank(method="average")
        n = pl.len()
        return pl.when(n > 1).then((r - 1.0) / (n - 1.0) - 0.5).otherwise(0.0)

    scored = pdf.with_columns(
        (
            0.35 * _rn("on_minus_id_5d")
            + 0.25 * _rn("gap_vs_id_1d")
            + 0.25 * _rn("trend_pullback")
            + 0.15 * _rn("rev_3d")
        ).alias("score")
    ).sort("score", descending=True)

    latest_date = str(scored["trade_date"].max())
    iso_date = f"{latest_date[:4]}-{latest_date[4:6]}-{latest_date[6:8]}" if len(latest_date) == 8 else latest_date
    n_total = scored.height
    eff_top = max(1, min(top_n, n_total))

    rows: list[ShortTermFactorRow] = []
    for idx, r in enumerate(scored.iter_rows(named=True), start=1):
        sym = str(r["symbol"])
        tag = "短线强共振" if idx <= eff_top else ("短期过热回避" if idx > n_total - eff_top else "中性观察")
        rows.append(
            ShortTermFactorRow(
                rank=idx,
                symbol=sym,
                name=name_map.get(sym, sym.partition(".")[0]),
                score=round(float(r["score"]), 3),
                close=round(float(r["close"]), 2),
                on_minus_id_5d_pct=round(float(r["on_minus_id_5d"]) * 100.0, 2),
                gap_vs_id_1d_pct=round(float(r["gap_vs_id_1d"]) * 100.0, 2),
                ret_3d_pct=round(float(r["ret_3d"]) * 100.0, 2),
                mom_20d_pct=round(float(r["mom_20d"]) * 100.0, 2),
                ann_vol_20d_pct=round(float(r["ann_vol_20"]) * 100.0, 1),
                above_ema20=bool(r["above_ema20"]),
                signal_tag=tag,
            )
        )

    return ShortTermFactorSnapshot(
        market=mkt,
        as_of_date=iso_date,
        total_stocks=n_total,
        top_n=eff_top,
        top_stocks=rows[:eff_top],
        bottom_stocks=list(reversed(rows[-eff_top:])),
        all_stocks=rows,
    )
