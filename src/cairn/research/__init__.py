"""Lightweight Polars-native quantitative factor research & firewall lab."""

from cairn.research.factor_lab import (
    CrossSectionalReport,
    FactorFirewall,
    FactorFirewallConfig,
    FactorRecord,
    PeriodMetrics,
    SplitConfig,
    TimingReport,
    cs_rank,
    cs_zscore,
    evaluate_cross_sectional_factor,
    evaluate_timing_factor,
    ts_corr,
    ts_zscore,
)

from cairn.research.rotation_scores import (
    DEFAULT_CROSS_ASSET_ETFS,
    CrossAssetScoreRow,
    CrossAssetSnapshot,
    SectorRotationSnapshot,
    SectorScoreRow,
    score_cross_asset_etfs,
    score_shenwan_l1_sectors,
)

__all__ = [
    "CrossAssetScoreRow",
    "CrossAssetSnapshot",
    "CrossSectionalReport",
    "DEFAULT_CROSS_ASSET_ETFS",
    "FactorFirewall",
    "FactorFirewallConfig",
    "FactorRecord",
    "PeriodMetrics",
    "SectorRotationSnapshot",
    "SectorScoreRow",
    "SplitConfig",
    "TimingReport",
    "cs_rank",
    "cs_zscore",
    "evaluate_cross_sectional_factor",
    "evaluate_timing_factor",
    "score_cross_asset_etfs",
    "score_shenwan_l1_sectors",
    "ts_corr",
    "ts_zscore",
]
