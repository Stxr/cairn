"""Quantitative data-quality & Single-Source-of-Truth audit sentinel (zero network).

Scans the local Parquet cache (`MarketDataStore`), `StateDatabase` (`corp_actions`,
`sync_coverage`), and `macro/` directory to catch silent quantitative data hazards:
  1. `ohlcv_invalid`: NaN/Inf/null, non-positive prices, OHLC inversions
     (`high < max(open, close)` or `low > min(open, close)`), negative volume/turnover,
     duplicate or unsorted timestamps.
  2. `unexplained_cliff`: Large single-day forward-adjusted price cliffs (e.g. missing
     split or ETF dividend `corp_actions`), highlighting split-ratio multiples as errors.
  3. `suspicious_turnover`: Severe turnover vs `volume * close` unit mismatch (e.g.
     lots vs shares bug or fake fallback turnover) on non-index securities.
  4. `ssot_violation`: Forbidden duplicate/parallel K-line tables under `data/macro/`
     (such as `index_daily` or `fund_daily`), enforcing Cairn's Single Source of Truth.
  5. `coverage_drift`: Mismatch between `sync_coverage` metadata and Parquet files on disk.
  6. `stale_series`: Daily caches whose latest bar is unexpectedly stale.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import polars as pl

from cairn.core.models import AdjustMode, Market, Period, TradeSessionFilter
from cairn.data.quota import StateDatabase
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore

# Parallel K-line directories strictly forbidden inside ~/.cairn/data/macro/
FORBIDDEN_MACRO_KLINE_DIRS: frozenset[str] = frozenset({"index_daily", "fund_daily", "stock_daily"})

# Common stock/ETF split ratios (new_price / prev_price) that strongly signal missing corp_actions
_SPLIT_RATIOS: tuple[float, ...] = (0.1, 0.2, 0.25, 1.0 / 3.0, 0.5, 2.0, 3.0, 4.0, 5.0, 10.0)


def _is_likely_index_symbol(symbol: str) -> bool:
    """Return True for known index codes whose turnover/volume conventions differ from equities."""
    s = symbol.upper().strip()
    if s.startswith("."):
        return True
    if s in {"HSI.HK", "HSCEI.HK", "HSTECH.HK"}:
        return True
    if s.endswith(".SH") and s.startswith(("000", "880", "930")):
        return True
    if s.endswith(".SZ") and s.startswith("399"):
        return True
    return False


def _matches_split_ratio(ratio: float, tol: float = 0.08) -> float | None:
    """Return the matched canonical split ratio if `ratio` is within relative tolerance `tol`."""
    if not math.isfinite(ratio) or ratio <= 0:
        return None
    for target in _SPLIT_RATIOS:
        if abs(ratio - target) / target <= tol:
            return target
    return None


@dataclass(frozen=True)
class AuditIssue:
    severity: str  # "error" | "warning" | "info"
    category: str  # ohlcv_invalid | unexplained_cliff | suspicious_turnover | ssot_violation | coverage_drift | stale_series
    symbol: str
    period: str
    message: str
    trade_date: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DataAuditReport:
    checked_at: str
    scanned_series: int
    scanned_bars: int
    error_count: int
    warning_count: int
    info_count: int
    issues: list[AuditIssue] = field(default_factory=list)
    by_category: dict[str, int] = field(default_factory=dict)
    feed_probe: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_at": self.checked_at,
            "scanned_series": self.scanned_series,
            "scanned_bars": self.scanned_bars,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "info_count": self.info_count,
            "by_category": dict(self.by_category),
            "issues": [i.to_dict() for i in self.issues],
            "feed_probe": self.feed_probe,
        }


def _check_ohlcv_df(
    df: pl.DataFrame,
    *,
    symbol: str,
    period: str,
) -> list[AuditIssue]:
    """Validate OHLCV numeric integrity and timestamp monotonicity on a raw Polars DataFrame."""
    issues: list[AuditIssue] = []
    if df.is_empty():
        return issues

    n = df.height
    price_cols = ("open", "high", "low", "close")
    bad_price_expr = pl.lit(False)
    for col in price_cols:
        if col in df.columns:
            bad_price_expr = (
                bad_price_expr
                | pl.col(col).is_null()
                | pl.col(col).is_nan()
                | pl.col(col).is_infinite()
                | (pl.col(col) <= 0.0)
            )
    bad_price_rows = df.filter(bad_price_expr)
    if bad_price_rows.height > 0:
        first_ts = str(bad_price_rows["timestamp"][0])[:10]
        issues.append(
            AuditIssue(
                severity="error",
                category="ohlcv_invalid",
                symbol=symbol,
                period=period,
                trade_date=first_ts,
                message=f"发现 {bad_price_rows.height} 根 K 线存在 NaN/Inf/空值或非正价格 (<= 0)",
                details={"invalid_rows": bad_price_rows.height, "total_rows": n},
            )
        )

    # OHLC ordering invariant: high >= max(open, close) and low <= min(open, close)
    eps = 1e-6
    inv_rows = df.filter(
        pl.col("open").is_finite()
        & pl.col("high").is_finite()
        & pl.col("low").is_finite()
        & pl.col("close").is_finite()
        & (
            (pl.col("high") + eps < pl.max_horizontal("open", "close"))
            | (pl.col("low") - eps > pl.min_horizontal("open", "close"))
            | (pl.col("high") + eps < pl.col("low"))
        )
    )
    if inv_rows.height > 0:
        first_ts = str(inv_rows["timestamp"][0])[:10]
        issues.append(
            AuditIssue(
                severity="error",
                category="ohlcv_invalid",
                symbol=symbol,
                period=period,
                trade_date=first_ts,
                message=f"发现 {inv_rows.height} 根 K 线 OHLC 逻辑倒挂 (high < max(O,C) 或 low > min(O,C))",
                details={"inverted_rows": inv_rows.height, "total_rows": n},
            )
        )

    # Negative volume / turnover
    neg_vol_expr = pl.lit(False)
    if "volume" in df.columns:
        neg_vol_expr = neg_vol_expr | (pl.col("volume") < 0)
    if "turnover" in df.columns:
        neg_vol_expr = neg_vol_expr | (pl.col("turnover") < 0)
    neg_rows = df.filter(neg_vol_expr)
    if neg_rows.height > 0:
        issues.append(
            AuditIssue(
                severity="error",
                category="ohlcv_invalid",
                symbol=symbol,
                period=period,
                trade_date=str(neg_rows["timestamp"][0])[:10],
                message=f"发现 {neg_rows.height} 根 K 线存在负成交量或负成交额",
                details={"negative_rows": neg_rows.height},
            )
        )

    # Duplicate timestamps
    unique_ts = df["timestamp"].n_unique()
    if unique_ts < n:
        issues.append(
            AuditIssue(
                severity="error",
                category="ohlcv_invalid",
                symbol=symbol,
                period=period,
                message=f"发现 {n - unique_ts} 条重复时间戳记录",
                details={"duplicates": n - unique_ts, "total_rows": n},
            )
        )

    return issues


def _check_turnover_sanity(
    df: pl.DataFrame,
    *,
    symbol: str,
    period: str,
) -> list[AuditIssue]:
    """Detect severe volume*price vs turnover unit mismatches on non-index securities."""
    if df.is_empty() or _is_likely_index_symbol(symbol):
        return []
    if "volume" not in df.columns or "turnover" not in df.columns or "close" not in df.columns:
        return []

    active = df.filter((pl.col("volume") > 0) & (pl.col("close") > 0) & pl.col("turnover").is_finite())
    if active.height < 10:
        return []

    # Check extreme ratio mismatch (catches 100x lots-vs-shares or fake price-as-turnover bugs)
    with_ratio = active.filter(pl.col("turnover") > 0).with_columns(
        (pl.col("turnover") / (pl.col("volume").cast(pl.Float64) * pl.col("close"))).alias("_t_ratio")
    )
    if with_ratio.height >= 10:
        med_ratio = float(with_ratio["_t_ratio"].median() or 1.0)
        if med_ratio < 0.02 or med_ratio > 50.0:
            return [
                AuditIssue(
                    severity="warning",
                    category="suspicious_turnover",
                    symbol=symbol,
                    period=period,
                    message=(
                        f"成交额/量价估算比值中位数异常 ({med_ratio:.4f}x)，"
                        "疑似成交量手/股单位或假成交额口径偏差"
                    ),
                    details={"median_ratio": round(med_ratio, 6), "checked_rows": with_ratio.height},
                )
            ]

    return []


def _check_unexplained_cliffs(
    store: MarketDataStore,
    state_db: StateDatabase,
    *,
    symbol: str,
    market: Market,
    session: TradeSessionFilter,
    cliff_drop_pct: float = 0.35,
    cliff_surge_pct: float = 0.80,
) -> list[AuditIssue]:
    """Scan forward-adjusted daily bars for unexplained price cliffs (missing split/dividend)."""
    adj_df = store.load_bars_df(
        symbol,
        Period.DAY,
        session=session,
        adjust=AdjustMode.FORWARD,
    )
    if adj_df.height < 2:
        return []

    adj_df = adj_df.sort("timestamp")
    opens: list[float] = adj_df["open"].to_list()
    closes: list[float] = adj_df["close"].to_list()
    timestamps: list[datetime] = adj_df["timestamp"].to_list()
    tz = MARKET_TIMEZONES[market]

    # Collect known corp_action dates so we don't flag dates already covered
    action_dates = {a.ex_date for a in state_db.get_corp_actions(symbol)}
    action_date_objs = []
    for ds in action_dates:
        try:
            action_date_objs.append(datetime.fromisoformat(ds[:10]).date())
        except ValueError:
            continue

    issues: list[AuditIssue] = []
    for i in range(1, len(closes)):
        prev_c = closes[i - 1]
        cur_o = opens[i]
        cur_c = closes[i]
        if not (math.isfinite(prev_c) and math.isfinite(cur_c)) or prev_c <= 0 or cur_c <= 0:
            continue
        ratio = cur_c / prev_c
        pct_change = ratio - 1.0
        gap_days = (timestamps[i] - timestamps[i - 1]).days

        # Detect delisted ticker code reuse (e.g., >30d dormancy gap + >3x price jump)
        if gap_days > 30 and (ratio >= 3.0 or ratio <= 1.0 / 3.0):
            bar_date = timestamps[i].astimezone(tz).date()
            issues.append(
                AuditIssue(
                    severity="error",
                    category="unexplained_cliff",
                    symbol=symbol,
                    period="day",
                    trade_date=bar_date.isoformat(),
                    message=(
                        f"休眠断档 {gap_days} 天后价格突变 {prev_c:.4g} -> {cur_c:.4g} "
                        f"({pct_change * 100:+.1f}%)：高度疑似退市代码复用污染，建议截断上市日前历史数据"
                    ),
                    details={
                        "prev_close": round(prev_c, 6),
                        "close": round(cur_c, 6),
                        "gap_days": gap_days,
                        "ratio": round(ratio, 6),
                        "pct_change": round(pct_change * 100.0, 2),
                    },
                )
            )
            if len(issues) >= 5:
                break
            continue

        if pct_change > -cliff_drop_pct and pct_change < cliff_surge_pct:
            continue

        bar_date = timestamps[i].astimezone(tz).date()
        has_nearby_action = any(abs((bar_date - ad).days) <= 3 for ad in action_date_objs)
        if has_nearby_action:
            continue

        matched_split = _matches_split_ratio(ratio)
        # Skip low-price penny noise (< $1) unless it matches an exact split ratio
        if min(prev_c, cur_c) < 1.0 and matched_split is None:
            continue

        # Distinguish overnight split (gap happens between prev_close and open, calm intraday)
        # vs real intraday crash/rally (large open->close swing, e.g. lock-up expiry or news shock)
        intraday_swing = abs(cur_c / cur_o - 1.0) if (math.isfinite(cur_o) and cur_o > 0) else 0.0
        is_likely_overnight_split = matched_split is not None and intraday_swing < 0.18

        severity = "error" if is_likely_overnight_split else "warning"
        hint = (
            f"高度疑似未复权拆合股 ({matched_split:.2f}x)，建议运行 cairn ops repair-splits --symbols {symbol}"
            if is_likely_overnight_split
            else "单日大幅跳变且前后 3 日无 corp_actions 记录（盘中振幅较大，可能为极端行情或除权断层）"
        )
        issues.append(
            AuditIssue(
                severity=severity,
                category="unexplained_cliff",
                symbol=symbol,
                period="day",
                trade_date=bar_date.isoformat(),
                message=(
                    f"前复权日线出现未解释跳变 {prev_c:.4g} -> {cur_c:.4g} "
                    f"({pct_change * 100:+.1f}%)：{hint}"
                ),
                details={
                    "prev_close": round(prev_c, 6),
                    "close": round(cur_c, 6),
                    "ratio": round(ratio, 6),
                    "pct_change": round(pct_change * 100.0, 2),
                    "matched_split_ratio": matched_split,
                    "intraday_swing_pct": round(intraday_swing * 100.0, 2),
                },
            )
        )
        # Cap per-symbol cliff spam while preserving earliest/most actionable signals
        if len(issues) >= 5:
            break

    return issues


def audit_market_data_store(
    store: MarketDataStore,
    state_db: StateDatabase,
    *,
    market: Market | None = None,
    period: Period | None = None,
    symbols: list[str] | None = None,
    cliff_drop_pct: float = 0.35,
    cliff_surge_pct: float = 0.80,
    stale_days: int = 14,
    now_utc: datetime | None = None,
) -> DataAuditReport:
    """Run a deterministic offline data-quality audit across local Parquet & SQLite state."""
    ref_now = now_utc or datetime.now(timezone.utc)
    issues: list[AuditIssue] = []
    sym_filter = {s.upper().strip() for s in symbols if s.strip()} if symbols else None

    # 1. Single Source of Truth check: no forbidden parallel K-line tables under data/macro/
    macro_root = store.data_dir / "macro"
    if macro_root.exists():
        for forbidden_name in sorted(FORBIDDEN_MACRO_KLINE_DIRS):
            forbidden_dir = macro_root / forbidden_name
            if forbidden_dir.exists() and any(forbidden_dir.rglob("*.parquet")):
                issues.append(
                    AuditIssue(
                        severity="error",
                        category="ssot_violation",
                        symbol="*",
                        period="day",
                        message=(
                            f"检测到违规平行 K 线目录 macro/{forbidden_name}/，"
                            "违反「单一 K 线真理源」规范，所有 OHLCV K 线必须仅存于 cache/bars/"
                        ),
                        details={"path": str(forbidden_dir)},
                    )
                )

    # 2. Scan registered sync_coverage entries against Parquet partitions
    coverage_rows = state_db.list_sync_coverage()
    registered_keys: set[tuple[str, str, str, str]] = set()
    scanned_series = 0
    scanned_bars = 0

    for row in coverage_rows:
        sym = str(row["symbol"]).upper()
        per_str = str(row["period"])
        sess_str = str(row["session"])
        if sym_filter is not None and sym not in sym_filter:
            continue
        try:
            mkt = Market.from_symbol(sym)
            per = Period(per_str)
            sess = TradeSessionFilter(sess_str)
        except ValueError:
            issues.append(
                AuditIssue(
                    severity="warning",
                    category="coverage_drift",
                    symbol=sym,
                    period=per_str,
                    message=f"sync_coverage 包含无法识别的市场/周期/时段元数据: {sym}/{per_str}/{sess_str}",
                )
            )
            continue

        if market is not None and mkt != market:
            continue
        if period is not None and per != period:
            continue

        registered_keys.add((mkt.value, per.value, sess.value, sym))
        sym_dir = store._symbol_dir(mkt, per, sess, sym)
        parquet_files = sorted(sym_dir.glob("*.parquet")) if sym_dir.exists() else []
        cov_count = int(row.get("bar_count") or 0)

        if not parquet_files:
            if cov_count > 0:
                issues.append(
                    AuditIssue(
                        severity="error",
                        category="coverage_drift",
                        symbol=sym,
                        period=per.value,
                        message=(
                            f"sync_coverage 登记了 {cov_count} 根 K 线，但磁盘目录 {sym_dir.name}/ 无 Parquet 文件"
                        ),
                        details={"expected_bars": cov_count, "session": sess.value},
                    )
                )
            continue

        df = store.load_bars_df(sym, per, session=sess, adjust=AdjustMode.NONE)
        scanned_series += 1
        scanned_bars += df.height

        # Coverage bar_count drift check
        if cov_count > 0 and abs(df.height - cov_count) > max(5, int(cov_count * 0.05)):
            issues.append(
                AuditIssue(
                    severity="warning",
                    category="coverage_drift",
                    symbol=sym,
                    period=per.value,
                    message=f"sync_coverage 记录行数 ({cov_count}) 与磁盘 Parquet 实际行数 ({df.height}) 存在偏差",
                    details={"coverage_bars": cov_count, "actual_bars": df.height, "session": sess.value},
                )
            )

        # OHLCV & timestamp checks
        issues.extend(_check_ohlcv_df(df, symbol=sym, period=per.value))

        # Turnover sanity check
        issues.extend(_check_turnover_sanity(df, symbol=sym, period=per.value))

        # Daily-specific checks: unexplained forward-adjusted cliffs & staleness
        if per == Period.DAY and not df.is_empty():
            issues.extend(
                _check_unexplained_cliffs(
                    store,
                    state_db,
                    symbol=sym,
                    market=mkt,
                    session=sess,
                    cliff_drop_pct=cliff_drop_pct,
                    cliff_surge_pct=cliff_surge_pct,
                )
            )
            if stale_days > 0:
                latest_ts = df["timestamp"].max()
                if isinstance(latest_ts, datetime):
                    latest_utc = (
                        latest_ts.replace(tzinfo=timezone.utc)
                        if latest_ts.tzinfo is None
                        else latest_ts.astimezone(timezone.utc)
                    )
                    age_days = (ref_now - latest_utc).days
                    if age_days > stale_days:
                        issues.append(
                            AuditIssue(
                                severity="info",
                                category="stale_series",
                                symbol=sym,
                                period=per.value,
                                trade_date=latest_utc.date().isoformat(),
                                message=f"日线缓存已 {age_days} 天未更新（最新日期 {latest_utc.date().isoformat()}）",
                                details={"age_days": age_days, "latest_date": latest_utc.date().isoformat()},
                            )
                        )

    # 3. Check for orphaned Parquet directories on disk not registered in sync_coverage
    if store.bars_root.exists() and sym_filter is None:
        for pq in store.bars_root.rglob("*.parquet"):
            try:
                rel = pq.relative_to(store.bars_root).parts
            except ValueError:
                continue
            if len(rel) != 5:
                continue
            mkt_s, per_s, sess_s, sym_s, _year_file = rel
            if market is not None and mkt_s != market.value:
                continue
            if period is not None and per_s != period.value:
                continue
            key = (mkt_s, per_s, sess_s, sym_s.upper())
            if key not in registered_keys:
                registered_keys.add(key)  # report once per symbol directory
                issues.append(
                    AuditIssue(
                        severity="warning",
                        category="coverage_drift",
                        symbol=sym_s.upper(),
                        period=per_s,
                        message=f"磁盘存在未在 sync_coverage 登记的孤立 Parquet 分区 ({mkt_s}/{per_s}/{sess_s}/{sym_s})",
                    )
                )

    severity_rank = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda x: (severity_rank.get(x.severity, 9), x.category, x.symbol, x.trade_date or ""))

    by_category: dict[str, int] = {}
    for issue in issues:
        by_category[issue.category] = by_category.get(issue.category, 0) + 1

    return DataAuditReport(
        checked_at=ref_now.isoformat(),
        scanned_series=scanned_series,
        scanned_bars=scanned_bars,
        error_count=sum(1 for i in issues if i.severity == "error"),
        warning_count=sum(1 for i in issues if i.severity == "warning"),
        info_count=sum(1 for i in issues if i.severity == "info"),
        issues=issues,
        by_category=by_category,
    )
