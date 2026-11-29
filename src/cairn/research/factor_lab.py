"""Lightweight Polars-native Factor Lab inspired by Microsoft Qlib & RD-Agent(Q).

Design principles (Occam's Razor):
- Pure Polars + Python stdlib (zero numpy/scipy/qlib/docker bloat).
- Strict zero-lookahead evaluation: factors computed on bar `t` close predict
  forward returns starting from `t+1` (or `t->t+h` open/close), split strictly
  into Train / Valid / Test eras.
- Quant Firewall & Deduplication: enforces sign consistency across eras,
  minimum IC / t-stat / monotonicity thresholds, and pairwise cross-sectional
  Spearman correlation deduplication against accepted factors.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import polars as pl


# =============================================================================
# 1. Polars Expression Operators (Qlib Expression Engine style, pure Polars)
# =============================================================================


def cs_rank(expr: pl.Expr, date_col: str = "trade_date") -> pl.Expr:
    """Cross-sectional percentile rank centered in [-0.5, 0.5] per trade_date."""
    r = expr.rank(method="average").over(date_col)
    n = expr.count().over(date_col)
    return pl.when(n > 1).then((r - 1.0) / (n - 1.0) - 0.5).otherwise(None)


def cs_zscore(expr: pl.Expr, date_col: str = "trade_date", clip: float = 3.0) -> pl.Expr:
    """Cross-sectional MAD-winsorized Z-score per trade_date."""
    med = expr.median().over(date_col)
    mad = (expr - med).abs().median().over(date_col) * 1.4826
    winsor = pl.when(mad > 1e-12).then(expr.clip(med - clip * mad, med + clip * mad)).otherwise(expr)
    mu = winsor.mean().over(date_col)
    sd = winsor.std().over(date_col)
    return pl.when(sd > 1e-12).then(((winsor - mu) / sd).clip(-clip, clip)).otherwise(0.0)


def ts_zscore(expr: pl.Expr, window: int, group_col: str = "symbol", min_periods: int | None = None) -> pl.Expr:
    """Rolling time-series Z-score per symbol (strictly causal)."""
    mp = min_periods if min_periods is not None else max(3, window // 2)
    mu = expr.rolling_mean(window_size=window, min_samples=mp).over(group_col)
    sd = expr.rolling_std(window_size=window, min_samples=mp).over(group_col)
    return pl.when(sd > 1e-12).then((expr - mu) / sd).otherwise(None)


def ts_corr(x: pl.Expr, y: pl.Expr, window: int, group_col: str = "symbol") -> pl.Expr:
    """Rolling Pearson correlation between two expressions per symbol."""
    return pl.rolling_corr(x, y, window_size=window, min_samples=max(4, window // 2)).over(group_col)


# =============================================================================
# 2. Split & Metric Data Models
# =============================================================================


@dataclass(frozen=True)
class SplitConfig:
    """Strict chronological Train / Valid / Test split boundaries (YYYYMMDD)."""

    train_start: str = "20160101"
    train_end: str = "20211231"
    valid_start: str = "20220101"
    valid_end: str = "20231231"
    test_start: str = "20240101"
    test_end: str = "20261231"

    def ranges(self) -> list[tuple[str, str, str]]:
        return [
            ("train", self.train_start, self.train_end),
            ("valid", self.valid_start, self.valid_end),
            ("test", self.test_start, self.test_end),
        ]


@dataclass(frozen=True)
class PeriodMetrics:
    """Cross-sectional factor performance within a single time split."""

    split: str
    days: int
    mean_rank_ic: float
    std_rank_ic: float
    rank_icir: float
    t_stat: float
    ic_win_rate: float
    mean_ic: float
    monotonicity: float
    q1_ann_ret_pct: float
    q5_ann_ret_pct: float
    ls_ann_ret_pct: float
    ls_sharpe: float
    top_excess_ann_pct: float
    top_excess_ir: float
    top_max_dd_pct: float
    avg_turnover: float
    net_top_excess_ann_pct: float
    net_top_excess_ir: float


@dataclass
class CrossSectionalReport:
    """Full multi-era evaluation report for a cross-sectional alpha factor."""

    name: str
    hypothesis: str
    horizon: int
    rebalance_freq: int
    direction: int  # +1 if higher factor -> higher return on Train, -1 if inverse
    splits: dict[str, PeriodMetrics]
    yearly_rank_ic: dict[str, float]
    max_corr_with_library: float = 0.0
    most_correlated_factor: str = ""
    passed_firewall: bool = False
    firewall_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TimingSplitMetrics:
    """Time-series timing factor metrics for a single era."""

    split: str
    days: int
    spearman_ic: float
    strategy_ann_ret_pct: float
    benchmark_ann_ret_pct: float
    excess_ann_ret_pct: float
    strategy_sharpe: float
    benchmark_sharpe: float
    strategy_max_dd_pct: float
    benchmark_max_dd_pct: float
    calmar: float
    avg_exposure_pct: float
    annual_turnover: float


@dataclass
class TimingReport:
    """Full multi-era evaluation report for a time-series regime/timing factor."""

    name: str
    hypothesis: str
    horizon: int
    direction: int
    splits: dict[str, TimingSplitMetrics]
    passed_firewall: bool = False
    firewall_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FactorFirewallConfig:
    """Quant Firewall thresholds inspired by RD-Agent(Q)."""

    min_train_abs_ic: float = 0.03
    min_valid_abs_ic: float = 0.025
    min_test_abs_ic: float = 0.015
    min_train_t_stat: float = 2.0
    min_valid_icir: float = 0.15
    min_monotonicity: float = 0.5
    max_pairwise_corr: float = 0.70
    require_same_sign_all_splits: bool = True


@dataclass
class FactorRecord:
    """Accepted factor entry in the Factor Firewall library."""

    name: str
    hypothesis: str
    direction: int
    report: CrossSectionalReport
    factor_df: pl.DataFrame  # columns: [trade_date, symbol, factor_val]


# =============================================================================
# 3. Pure-Python Statistical & Portfolio Helpers
# =============================================================================


def _spearman_corr_lists(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0

    def _ranks(vals: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: vals[i])
        out = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg_r = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                out[order[k]] = avg_r
            i = j + 1
        return out

    rx = _ranks(xs)
    ry = _ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx <= 1e-18 or vy <= 1e-18:
        return 0.0
    return cov / math.sqrt(vx * vy)


def _mean_std(vals: list[float]) -> tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    mu = sum(vals) / n
    if n < 2:
        return mu, 0.0
    var = sum((v - mu) ** 2 for v in vals) / (n - 1)
    return mu, math.sqrt(max(0.0, var))


def _compound_ann_return(period_returns: list[float], periods_per_year: float) -> float:
    if not period_returns:
        return 0.0
    nav = 1.0
    for r in period_returns:
        nav *= max(1e-6, 1.0 + r)
    years = len(period_returns) / periods_per_year
    if years <= 0:
        return 0.0
    return (nav ** (1.0 / years) - 1.0) * 100.0


def _max_drawdown_pct(period_returns: list[float]) -> float:
    nav = 1.0
    peak = 1.0
    mdd = 0.0
    for r in period_returns:
        nav *= max(1e-6, 1.0 + r)
        if nav > peak:
            peak = nav
        dd = (peak - nav) / peak
        if dd > mdd:
            mdd = dd
    return mdd * 100.0


def _sharpe(period_returns: list[float], periods_per_year: float) -> float:
    mu, sd = _mean_std(period_returns)
    if sd <= 1e-12:
        return 0.0
    return (mu / sd) * math.sqrt(periods_per_year)


# =============================================================================
# 4. Cross-Sectional Factor Evaluator
# =============================================================================


def _eval_cs_slice(
    df: pl.DataFrame,
    split: str,
    *,
    direction: int,
    horizon: int,
    rebalance_freq: int,
    top_k: int,
    cost_bps_one_way: float,
    min_cross_section: int,
) -> PeriodMetrics:
    """Evaluate oriented cross-sectional factor on a single chronological slice."""
    if df.is_empty():
        return PeriodMetrics(split, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    # Orient factor by Train direction so positive = bullish
    oriented = df.with_columns((pl.col("factor_val") * float(direction)).alias("_f"))

    # Compute daily cross-sectional Spearman (RankIC) and Pearson IC vectorized in Polars
    daily_ic = (
        oriented.with_columns(
            pl.col("_f").rank(method="average").over("trade_date").alias("_fr"),
            pl.col("fwd_ret").rank(method="average").over("trade_date").alias("_rr"),
            pl.len().over("trade_date").alias("_n"),
        )
        .filter(pl.col("_n") >= min_cross_section)
        .group_by("trade_date")
        .agg(
            pl.corr("_fr", "_rr").alias("rank_ic"),
            pl.corr("_f", "fwd_ret").alias("ic"),
        )
        .filter(pl.col("rank_ic").is_finite() & pl.col("ic").is_finite())
        .sort("trade_date")
    )

    rank_ics = daily_ic["rank_ic"].to_list()
    ics = daily_ic["ic"].to_list()
    n_days = len(rank_ics)
    if n_days == 0:
        return PeriodMetrics(split, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    mean_ric, std_ric = _mean_std(rank_ics)
    mean_ic, _ = _mean_std(ics)
    icir = (mean_ric / std_ric) if std_ric > 1e-12 else 0.0
    # Adjust t-stat for overlapping horizon autocorrelation (effective N ≈ n_days / max(1, horizon))
    eff_n = max(1.0, n_days / max(1.0, float(horizon)))
    t_stat = icir * math.sqrt(eff_n)
    win_rate = sum(1 for x in rank_ics if x > 0) / n_days

    # Non-overlapping rebalance portfolio simulation (step = rebalance_freq trading days)
    all_dates = daily_ic["trade_date"].to_list()
    rebal_dates = all_dates[:: max(1, rebalance_freq)]
    periods_per_year = 242.0 / max(1, rebalance_freq)

    rebal_df = oriented.filter(pl.col("trade_date").is_in(rebal_dates)).sort(["trade_date", "_f"])
    by_date = rebal_df.partition_by("trade_date", as_dict=True)

    q_rets: list[list[float]] = [[] for _ in range(5)]
    ls_rets: list[float] = []
    top_gross_rets: list[float] = []
    top_net_rets: list[float] = []
    bench_rets: list[float] = []
    turnovers: list[float] = []
    prev_holdings: set[str] = set()

    for d in rebal_dates:
        sub = by_date.get((d,))
        if sub is None or sub.height < min_cross_section:
            continue
        syms = sub["symbol"].to_list()
        rets = sub["fwd_ret"].to_list()
        n = len(syms)
        eq_bench = sum(rets) / n
        bench_rets.append(eq_bench)

        # Quintiles Q1 (lowest) .. Q5 (highest)
        for q in range(5):
            lo = int(round(q * n / 5.0))
            hi = int(round((q + 1) * n / 5.0))
            seg = rets[lo:hi]
            q_rets[q].append(sum(seg) / len(seg) if seg else 0.0)

        q1_r = q_rets[0][-1]
        q5_r = q_rets[4][-1]
        ls_rets.append(q5_r - q1_r)

        # Top-K long portfolio
        k = min(top_k, n)
        picked_syms = set(syms[-k:])
        top_r = sum(rets[-k:]) / k
        if prev_holdings:
            changed = len(picked_syms.symmetric_difference(prev_holdings)) / (2.0 * k)
        else:
            changed = 1.0
        turnovers.append(changed)
        prev_holdings = picked_syms

        # Two-way cost applied to turnover fraction (buy + sell = 2 * cost_bps_one_way)
        cost = changed * (2.0 * cost_bps_one_way / 10_000.0)
        top_gross_rets.append(top_r)
        top_net_rets.append(top_r - cost)

    q_ann = [_compound_ann_return(qr, periods_per_year) for qr in q_rets]
    mono = _spearman_corr_lists([1.0, 2.0, 3.0, 4.0, 5.0], q_ann) if q_rets[0] else 0.0

    ls_ann = _compound_ann_return(ls_rets, periods_per_year)
    ls_sh = _sharpe(ls_rets, periods_per_year)

    excess_gross = [a - b for a, b in zip(top_gross_rets, bench_rets)]
    excess_net = [a - b for a, b in zip(top_net_rets, bench_rets)]
    top_exc_ann = _compound_ann_return(excess_gross, periods_per_year)
    top_exc_ir = _sharpe(excess_gross, periods_per_year)
    net_exc_ann = _compound_ann_return(excess_net, periods_per_year)
    net_exc_ir = _sharpe(excess_net, periods_per_year)
    top_mdd = _max_drawdown_pct(top_net_rets)
    avg_to = sum(turnovers) / len(turnovers) if turnovers else 0.0

    return PeriodMetrics(
        split=split,
        days=n_days,
        mean_rank_ic=round(mean_ric, 5),
        std_rank_ic=round(std_ric, 5),
        rank_icir=round(icir, 4),
        t_stat=round(t_stat, 3),
        ic_win_rate=round(win_rate * 100.0, 2),
        mean_ic=round(mean_ic, 5),
        monotonicity=round(mono, 3),
        q1_ann_ret_pct=round(q_ann[0], 2),
        q5_ann_ret_pct=round(q_ann[4], 2),
        ls_ann_ret_pct=round(ls_ann, 2),
        ls_sharpe=round(ls_sh, 3),
        top_excess_ann_pct=round(top_exc_ann, 2),
        top_excess_ir=round(top_exc_ir, 3),
        top_max_dd_pct=round(top_mdd, 2),
        avg_turnover=round(avg_to, 3),
        net_top_excess_ann_pct=round(net_exc_ann, 2),
        net_top_excess_ir=round(net_exc_ir, 3),
    )


def evaluate_cross_sectional_factor(
    panel: pl.DataFrame,
    *,
    name: str,
    hypothesis: str,
    factor_col: str,
    fwd_ret_col: str,
    horizon: int = 20,
    rebalance_freq: int | None = None,
    top_k: int = 5,
    cost_bps_one_way: float = 15.0,
    min_cross_section: int = 10,
    split_cfg: SplitConfig | None = None,
    fixed_direction: int | None = None,
) -> CrossSectionalReport:
    """Evaluate a cross-sectional factor across Train / Valid / Test eras with zero lookahead.

    Direction (+1 or -1) is inferred strictly on the Train split (unless `fixed_direction` is given)
    and frozen for Valid and Test splits.
    """
    cfg = split_cfg or SplitConfig()
    reb = rebalance_freq if rebalance_freq is not None else horizon

    clean = (
        panel.select(
            pl.col("trade_date").cast(pl.String),
            pl.col("symbol").cast(pl.String),
            pl.col(factor_col).cast(pl.Float64).alias("factor_val"),
            pl.col(fwd_ret_col).cast(pl.Float64).alias("fwd_ret"),
        )
        .filter(pl.col("factor_val").is_finite() & pl.col("fwd_ret").is_finite())
        .sort(["trade_date", "symbol"])
    )

    # Infer factor sign ONLY on train split
    if fixed_direction in (-1, 1):
        direction = int(fixed_direction)
    else:
        train_slice = clean.filter(
            (pl.col("trade_date") >= cfg.train_start) & (pl.col("trade_date") <= cfg.train_end)
        )
        probe = _eval_cs_slice(
            train_slice,
            "train",
            direction=1,
            horizon=horizon,
            rebalance_freq=reb,
            top_k=top_k,
            cost_bps_one_way=cost_bps_one_way,
            min_cross_section=min_cross_section,
        )
        direction = 1 if probe.mean_rank_ic >= 0 else -1

    splits: dict[str, PeriodMetrics] = {}
    for split_name, s_start, s_end in cfg.ranges():
        sub = clean.filter((pl.col("trade_date") >= s_start) & (pl.col("trade_date") <= s_end))
        splits[split_name] = _eval_cs_slice(
            sub,
            split_name,
            direction=direction,
            horizon=horizon,
            rebalance_freq=reb,
            top_k=top_k,
            cost_bps_one_way=cost_bps_one_way,
            min_cross_section=min_cross_section,
        )

    # Year-by-year RankIC stability
    oriented = clean.with_columns(
        (pl.col("factor_val") * float(direction)).alias("_f"),
        pl.col("trade_date").str.slice(0, 4).alias("_year"),
    )
    daily_ic = (
        oriented.with_columns(
            pl.col("_f").rank(method="average").over("trade_date").alias("_fr"),
            pl.col("fwd_ret").rank(method="average").over("trade_date").alias("_rr"),
            pl.len().over("trade_date").alias("_n"),
        )
        .filter(pl.col("_n") >= min_cross_section)
        .group_by(["_year", "trade_date"])
        .agg(pl.corr("_fr", "_rr").alias("rank_ic"))
        .filter(pl.col("rank_ic").is_finite())
        .group_by("_year")
        .agg(pl.col("rank_ic").mean().alias("mean_rank_ic"))
        .sort("_year")
    )
    yearly = {str(r["_year"]): round(float(r["mean_rank_ic"]), 4) for r in daily_ic.to_dicts()}

    return CrossSectionalReport(
        name=name,
        hypothesis=hypothesis,
        horizon=horizon,
        rebalance_freq=reb,
        direction=direction,
        splits=splits,
        yearly_rank_ic=yearly,
    )


# =============================================================================
# 5. Time-Series Regime / Timing Factor Evaluator (Zero Lookahead)
# =============================================================================


def evaluate_timing_factor(
    df: pl.DataFrame,
    *,
    name: str,
    hypothesis: str,
    factor_col: str,
    daily_ret_col: str = "next_ret_1d",
    fwd_ret_col: str = "fwd_ret_20d",
    horizon: int = 20,
    expanding_quantile: float = 0.50,
    min_warmup: int = 120,
    cost_bps_one_way: float = 10.0,
    split_cfg: SplitConfig | None = None,
    fixed_direction: int | None = None,
) -> TimingReport:
    """Evaluate a time-series macro/sentiment/breadth timing factor strictly out-of-sample.

    Uses strictly causal expanding quantile threshold (no full-sample peeking) to convert
    continuous factor score into [0, 1] equity weight executed on next day's return.
    """
    cfg = split_cfg or SplitConfig()
    clean = (
        df.select(
            pl.col("trade_date").cast(pl.String),
            pl.col(factor_col).cast(pl.Float64).alias("f"),
            pl.col(daily_ret_col).cast(pl.Float64).alias("r1"),
            pl.col(fwd_ret_col).cast(pl.Float64).alias("rf"),
        )
        .filter(pl.col("f").is_finite() & pl.col("r1").is_finite())
        .sort("trade_date")
    )

    # Determine direction strictly on train split
    if fixed_direction in (-1, 1):
        direction = int(fixed_direction)
    else:
        tr = clean.filter(
            (pl.col("trade_date") >= cfg.train_start)
            & (pl.col("trade_date") <= cfg.train_end)
            & pl.col("rf").is_finite()
        )
        ic_tr = _spearman_corr_lists(tr["f"].to_list(), tr["rf"].to_list()) if tr.height >= 20 else 0.0
        direction = 1 if ic_tr >= 0 else -1

    # Strictly causal expanding quantile threshold
    dates = clean["trade_date"].to_list()
    fvals = [x * float(direction) for x in clean["f"].to_list()]
    r1s = clean["r1"].to_list()
    rfs = clean["rf"].to_list()

    hist: list[float] = []
    weights: list[float] = []
    for val in fvals:
        hist.append(val)
        if len(hist) < min_warmup:
            weights.append(0.5)
            continue
        sorted_h = sorted(hist)
        q_idx = min(len(sorted_h) - 1, max(0, int(expanding_quantile * (len(sorted_h) - 1))))
        thresh = sorted_h[q_idx]
        weights.append(1.0 if val >= thresh else 0.0)

    splits: dict[str, TimingSplitMetrics] = {}
    for split_name, s_start, s_end in cfg.ranges():
        idxs = [i for i, d in enumerate(dates) if s_start <= d <= s_end]
        if len(idxs) < 20:
            splits[split_name] = TimingSplitMetrics(split_name, len(idxs), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
            continue
        sf = [fvals[i] for i in idxs if rfs[i] is not None and math.isfinite(rfs[i])]
        srf = [rfs[i] for i in idxs if rfs[i] is not None and math.isfinite(rfs[i])]
        sp_ic = _spearman_corr_lists(sf, srf) if len(sf) >= 20 else 0.0

        strat_rets: list[float] = []
        bench_rets: list[float] = []
        turnovers: list[float] = []
        exps: list[float] = []
        prev_w = weights[idxs[0] - 1] if idxs[0] > 0 else 0.0
        for i in idxs:
            w = weights[i]
            to = abs(w - prev_w)
            prev_w = w
            cost = to * (cost_bps_one_way / 10_000.0)
            strat_rets.append(w * r1s[i] - cost)
            bench_rets.append(r1s[i])
            turnovers.append(to)
            exps.append(w)

        s_ann = _compound_ann_return(strat_rets, 242.0)
        b_ann = _compound_ann_return(bench_rets, 242.0)
        s_sh = _sharpe(strat_rets, 242.0)
        b_sh = _sharpe(bench_rets, 242.0)
        s_mdd = _max_drawdown_pct(strat_rets)
        b_mdd = _max_drawdown_pct(bench_rets)
        calmar = (s_ann / s_mdd) if s_mdd > 1e-6 else 0.0
        ann_to = (sum(turnovers) / len(turnovers)) * 242.0

        splits[split_name] = TimingSplitMetrics(
            split=split_name,
            days=len(idxs),
            spearman_ic=round(sp_ic, 4),
            strategy_ann_ret_pct=round(s_ann, 2),
            benchmark_ann_ret_pct=round(b_ann, 2),
            excess_ann_ret_pct=round(s_ann - b_ann, 2),
            strategy_sharpe=round(s_sh, 3),
            benchmark_sharpe=round(b_sh, 3),
            strategy_max_dd_pct=round(s_mdd, 2),
            benchmark_max_dd_pct=round(b_mdd, 2),
            calmar=round(calmar, 3),
            avg_exposure_pct=round(sum(exps) / len(exps) * 100.0, 1),
            annual_turnover=round(ann_to, 2),
        )

    tr_m = splits["train"]
    va_m = splits["valid"]
    te_m = splits["test"]
    notes: list[str] = []
    passed = True
    if tr_m.spearman_ic < 0.05:
        passed = False
        notes.append(f"train_ic_low({tr_m.spearman_ic:.3f})")
    if va_m.spearman_ic <= 0:
        passed = False
        notes.append(f"valid_ic_flipped({va_m.spearman_ic:.3f})")
    if te_m.spearman_ic <= 0:
        passed = False
        notes.append(f"test_ic_flipped({te_m.spearman_ic:.3f})")
    if va_m.strategy_sharpe <= va_m.benchmark_sharpe and te_m.strategy_sharpe <= te_m.benchmark_sharpe:
        passed = False
        notes.append("no_sharpe_improvement_oos")

    return TimingReport(
        name=name,
        hypothesis=hypothesis,
        horizon=horizon,
        direction=direction,
        splits=splits,
        passed_firewall=passed,
        firewall_notes=notes or ["PASSED"],
    )


# =============================================================================
# 6. Quant Firewall & Pairwise Deduplication (RD-Agent(Q) inspired)
# =============================================================================


class FactorFirewall:
    """Maintains an orthogonal library of validated factors and rejects overfit/redundant candidates."""

    def __init__(self, config: FactorFirewallConfig | None = None) -> None:
        self.config = config or FactorFirewallConfig()
        self.accepted: list[FactorRecord] = []
        self.history: list[CrossSectionalReport] = []

    def pairwise_cs_corr(self, df_a: pl.DataFrame, df_b: pl.DataFrame) -> float:
        """Mean daily cross-sectional Spearman correlation between two factor DataFrames."""
        joined = df_a.join(df_b, on=["trade_date", "symbol"], how="inner", suffix="_b")
        if joined.is_empty():
            return 0.0
        daily = (
            joined.with_columns(
                pl.col("factor_val").rank(method="average").over("trade_date").alias("_ra"),
                pl.col("factor_val_b").rank(method="average").over("trade_date").alias("_rb"),
                pl.len().over("trade_date").alias("_n"),
            )
            .filter(pl.col("_n") >= 5)
            .group_by("trade_date")
            .agg(pl.corr("_ra", "_rb").alias("c"))
            .filter(pl.col("c").is_finite())
        )
        if daily.is_empty():
            return 0.0
        return float(daily["c"].mean() or 0.0)

    def submit(
        self,
        report: CrossSectionalReport,
        factor_df: pl.DataFrame,
        *,
        allow_replace: bool = False,
    ) -> bool:
        """Validate a candidate factor against Firewall rules and deduplicate against library."""
        cfg = self.config
        tr = report.splits["train"]
        va = report.splits["valid"]
        te = report.splits["test"]
        notes: list[str] = []
        ok = True

        # 1. Statistical power & out-of-sample sign consistency
        if tr.mean_rank_ic < cfg.min_train_abs_ic:
            ok = False
            notes.append(f"train_ic<{cfg.min_train_abs_ic}({tr.mean_rank_ic:.4f})")
        if tr.t_stat < cfg.min_train_t_stat:
            ok = False
            notes.append(f"train_t<{cfg.min_train_t_stat}({tr.t_stat:.2f})")
        if cfg.require_same_sign_all_splits and (va.mean_rank_ic <= 0 or te.mean_rank_ic <= 0):
            ok = False
            notes.append(f"oos_sign_flip(valid={va.mean_rank_ic:.4f},test={te.mean_rank_ic:.4f})")
        if va.mean_rank_ic < cfg.min_valid_abs_ic:
            ok = False
            notes.append(f"valid_ic<{cfg.min_valid_abs_ic}({va.mean_rank_ic:.4f})")
        if te.mean_rank_ic < cfg.min_test_abs_ic:
            ok = False
            notes.append(f"test_ic<{cfg.min_test_abs_ic}({te.mean_rank_ic:.4f})")
        if va.rank_icir < cfg.min_valid_icir:
            ok = False
            notes.append(f"valid_icir<{cfg.min_valid_icir}({va.rank_icir:.3f})")
        if tr.monotonicity < cfg.min_monotonicity:
            ok = False
            notes.append(f"train_mono<{cfg.min_monotonicity}({tr.monotonicity:.2f})")

        # 2. Prepare oriented factor slice for deduplication
        oriented_df = factor_df.select(
            pl.col("trade_date").cast(pl.String),
            pl.col("symbol").cast(pl.String),
            (pl.col("factor_val").cast(pl.Float64) * float(report.direction)).alias("factor_val"),
        ).filter(pl.col("factor_val").is_finite())

        max_corr = 0.0
        most_corr_name = ""
        most_corr_idx = -1
        for idx, rec in enumerate(self.accepted):
            c = abs(self.pairwise_cs_corr(oriented_df, rec.factor_df))
            if c > max_corr:
                max_corr = c
                most_corr_name = rec.name
                most_corr_idx = idx

        report.max_corr_with_library = round(max_corr, 4)
        report.most_correlated_factor = most_corr_name

        if ok and max_corr > cfg.max_pairwise_corr:
            existing = self.accepted[most_corr_idx]
            if allow_replace and (va.rank_icir > existing.report.splits["valid"].rank_icir * 1.15):
                notes.append(f"REPLACED({existing.name},corr={max_corr:.2f})")
                self.accepted[most_corr_idx] = FactorRecord(
                    name=report.name,
                    hypothesis=report.hypothesis,
                    direction=report.direction,
                    report=report,
                    factor_df=oriented_df,
                )
            else:
                ok = False
                notes.append(f"redundant_with_{most_corr_name}(corr={max_corr:.2f})")
        elif ok:
            notes.append("ACCEPTED")
            self.accepted.append(
                FactorRecord(
                    name=report.name,
                    hypothesis=report.hypothesis,
                    direction=report.direction,
                    report=report,
                    factor_df=oriented_df,
                )
            )

        report.passed_firewall = ok
        report.firewall_notes = notes
        self.history.append(report)
        return ok

    def summary_table(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for r in self.history:
            tr, va, te = r.splits["train"], r.splits["valid"], r.splits["test"]
            rows.append(
                {
                    "factor": r.name,
                    "dir": "+" if r.direction > 0 else "-",
                    "train_ic": tr.mean_rank_ic,
                    "train_t": tr.t_stat,
                    "valid_ic": va.mean_rank_ic,
                    "valid_icir": va.rank_icir,
                    "test_ic": te.mean_rank_ic,
                    "test_net_exc%": te.net_top_excess_ann_pct,
                    "test_ir": te.net_top_excess_ir,
                    "max_corr": r.max_corr_with_library,
                    "status": "PASS" if r.passed_firewall else "FAIL",
                    "notes": "; ".join(r.firewall_notes),
                }
            )
        return rows
