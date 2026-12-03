import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { EChartsOption } from "echarts";
import {
  AlertTriangle,
  ArrowUpRight,
  CandlestickChart,
  Check,
  Layers,
  Loader2,
  Sparkles,
  TrendingUp,
  Trophy,
} from "lucide-react";
import { EChartBox } from "../components/charts/EChartBox";
import { EquityDrawdownChart } from "../components/charts/EquityDrawdownChart";
import { KlineChart } from "../components/charts/KlineChart";
import { HelpPopover } from "../components/ui/HelpPopover";
import { NumberInput } from "../components/ui/NumberInput";
import { RecentSymbolChips } from "../components/ui/RecentSymbolChips";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput, SymbolMultiInput } from "../components/ui/SymbolInput";
import {
  CustomDateRangeRow,
  TimeWindowSelect,
  resolveTimeWindowQuery,
} from "../components/ui/TimeWindowControls";
import { useRecentSymbols } from "../hooks/useRecentSymbols";
import { api, formatMoney, formatSignedPct, marketBadgeStyle } from "../lib/api";
import {
  BACKTEST_ADJUST_OPTIONS,
  BACKTEST_CASH_YIELD_OPTIONS,
  BACKTEST_PERIOD_OPTIONS,
  BACKTEST_SESSION_OPTIONS,
  type BacktestCommonPrefs,
  DEFAULT_BACKTEST_COMMON_PREFS,
  buildBacktestDaysOptions,
  buildDefaultStrategyParams,
  extractBacktestPrefsFromQuery,
  updateBacktestCommonPrefs,
  useBacktestCommonPrefs,
} from "../lib/backtestPrefs";
import { getStrategyHelp } from "../lib/glossary";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  AiStatus,
  BacktestBatchResponse,
  BacktestCompareStrategiesResponse,
  BacktestRunResponse,
  BacktestSummary,
  BarPoint,
  CacheItem,
  CompareMetric,
  Period,
  StrategyMeta,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];

const DAYS_OPTIONS: SelectOption<string>[] = buildBacktestDaysOptions("全部本地缓存");

const COMPARE_COMMON_DEFAULTS: BacktestCommonPrefs = {
  ...DEFAULT_BACKTEST_COMMON_PREFS,
};

const COMPARE_METRIC_OPTIONS: SelectOption<CompareMetric>[] = [
  { value: "sharpe_ratio", label: "夏普比率" },
  { value: "total_return_pct", label: "策略总收益" },
  { value: "alpha_pct", label: "超额收益 (α)" },
  { value: "calmar_ratio", label: "卡玛比率" },
  { value: "sortino_ratio", label: "索提诺比率" },
  { value: "win_rate_pct", label: "胜率" },
  { value: "profit_factor", label: "盈亏比 (PF)" },
  { value: "max_drawdown_pct", label: "最小最大回撤" },
];

function sortByCompareMetric<T extends BacktestSummary>(rows: T[], metric: CompareMetric): T[] {
  const asc = metric === "max_drawdown_pct";
  return rows.toSorted((a, b) => {
    const va = Number(a[metric] ?? 0);
    const vb = Number(b[metric] ?? 0);
    if (va !== vb) return asc ? va - vb : vb - va;
    if (b.sharpe_ratio !== a.sharpe_ratio) return b.sharpe_ratio - a.sharpe_ratio;
    return b.total_return_pct - a.total_return_pct;
  });
}

function formatMetricValue(row: BacktestSummary, metric: CompareMetric): string {
  switch (metric) {
    case "total_return_pct":
      return formatSignedPct(row.total_return_pct);
    case "alpha_pct":
      return formatSignedPct(row.alpha_pct);
    case "calmar_ratio":
      return row.calmar_ratio.toFixed(2);
    case "sortino_ratio":
      return row.sortino_ratio.toFixed(2);
    case "win_rate_pct":
      return `${row.win_rate_pct.toFixed(1)}%`;
    case "profit_factor":
      return row.profit_factor.toFixed(2);
    case "max_drawdown_pct":
      return `-${row.max_drawdown_pct.toFixed(2)}%`;
    default:
      return row.sharpe_ratio.toFixed(2);
  }
}

interface InspectTarget {
  key: string;
  symbol: string;
  period: Period;
  strategyType: string;
  strategyLabel: string;
  params: Record<string, number>;
}

const VALID_COMPARE_METRICS: readonly CompareMetric[] = [
  "sharpe_ratio",
  "total_return_pct",
  "alpha_pct",
  "calmar_ratio",
  "sortino_ratio",
  "win_rate_pct",
  "profit_factor",
  "max_drawdown_pct",
];

function parseSymbolsList(raw: string | null): string[] {
  if (!raw) return [];
  return Array.from(
    new Set(
      raw
        .split(",")
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean)
    )
  ).slice(0, 20);
}

interface StrategyCompareViewProps {
  active?: boolean;
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  strategies: StrategyMeta[];
  aiStatus?: AiStatus | null;
  onOpenInWorkbench: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

export function StrategyCompareView({
  active = true,
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  aiStatus,
  onOpenInWorkbench,
  onResolveSymbolName,
  onDataChanged,
}: StrategyCompareViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("compare"), []);
  const initialPrefPatchRef = useRef(false);
  if (!initialPrefPatchRef.current) {
    initialPrefPatchRef.current = true;
    const patch = extractBacktestPrefsFromQuery(initialQuery);
    if (Object.keys(patch).length > 0) {
      updateBacktestCommonPrefs(patch);
    }
  }

  const [mode, setMode] = useState<"strategies" | "symbols">(() =>
    readEnumParam(initialQuery, "mode", ["strategies", "symbols"] as const, "strategies")
  );

  // Shared backtest config (persisted in localStorage & synced across all backtest views)
  const { prefs, setPref, updatePrefs } = useBacktestCommonPrefs(COMPARE_COMMON_DEFAULTS);
  const {
    period,
    adjust,
    session,
    daysPreset,
    startDate,
    endDate,
    capital,
    positionPct,
    cashYield,
    slippageBps,
    autoSync,
  } = prefs;
  const [compareMetric, setCompareMetric] = useState<CompareMetric>(() =>
    readEnumParam<CompareMetric>(initialQuery, "metric", VALID_COMPARE_METRICS, "sharpe_ratio")
  );

  // Mode 1: Single symbol -> compare multiple strategies
  const [targetSymbol, setTargetSymbol] = useState<string>(
    () =>
      initialQuery.get("symbol")?.trim().toUpperCase() ||
      cacheItems[0]?.symbol ||
      universeSymbols[0]?.symbol ||
      "700.HK"
  );
  const {
    items: recentSymbols,
    record: recordRecentSymbol,
    remove: removeRecentSymbol,
  } = useRecentSymbols("cairn.recent_symbols.compare.v1", 5);
  const [selectedStrategies, setSelectedStrategies] = useState<string[]>([]);
  const [stratLoading, setStratLoading] = useState(false);
  const [stratResult, setStratResult] = useState<BacktestCompareStrategiesResponse | null>(null);

  // Mode 2: Single strategy -> compare multiple symbols
  const [pickedStrategy, setPickedStrategy] = useState<string>(
    () => initialQuery.get("strategy")?.trim() || strategies[0]?.type || "vwap_reversion"
  );
  const [pickedParams, setPickedParams] = useState<Record<string, number>>(() =>
    buildDefaultStrategyParams(
      strategies,
      initialQuery.get("strategy")?.trim() || strategies[0]?.type || "vwap_reversion"
    )
  );
  const [compareSymbols, setCompareSymbols] = useState<string[]>(() =>
    parseSymbolsList(initialQuery.get("symbols"))
  );
  const [batchLoading, setBatchLoading] = useState(false);
  const [batchResult, setBatchResult] = useState<BacktestBatchResponse | null>(null);

  useTabQuerySync(
    "compare",
    active,
    {
      mode: mode !== "strategies" ? mode : undefined,
      symbol: mode === "strategies" ? targetSymbol.trim().toUpperCase() || undefined : undefined,
      strategy: mode === "symbols" ? pickedStrategy || undefined : undefined,
      symbols:
        mode === "symbols" && compareSymbols.length > 0
          ? compareSymbols.slice(0, 20).join(",")
          : undefined,
      period: period !== "1h" ? period : undefined,
      metric: compareMetric !== "sharpe_ratio" ? compareMetric : undefined,
      days: daysPreset !== "365" ? daysPreset : undefined,
      start: daysPreset === "custom" && startDate ? startDate : undefined,
      end: daysPreset === "custom" && endDate ? endDate : undefined,
      adjust: adjust !== "forward" ? adjust : undefined,
      session: session !== "intraday" ? session : undefined,
      capital: capital !== COMPARE_COMMON_DEFAULTS.capital ? capital : undefined,
      pos: positionPct !== COMPARE_COMMON_DEFAULTS.positionPct ? positionPct : undefined,
      yield: cashYield !== COMPARE_COMMON_DEFAULTS.cashYield ? cashYield : undefined,
      slippage: slippageBps !== COMPARE_COMMON_DEFAULTS.slippageBps ? slippageBps : undefined,
    },
    (params) => {
      const prefPatch = extractBacktestPrefsFromQuery(params);
      if (Object.keys(prefPatch).length > 0) {
        updatePrefs(prefPatch);
      }
      const nextMode = readEnumParam(params, "mode", ["strategies", "symbols"] as const, "strategies");
      setMode(nextMode);
      const nextSym = params.get("symbol")?.trim().toUpperCase();
      if (nextSym) setTargetSymbol(nextSym);
      const nextStrat = params.get("strategy")?.trim();
      if (nextStrat) {
        setPickedStrategy(nextStrat);
        setPickedParams(buildDefaultStrategyParams(strategies, nextStrat));
      }
      if (params.has("symbols")) {
        setCompareSymbols(parseSymbolsList(params.get("symbols")));
      }
      setCompareMetric(
        readEnumParam<CompareMetric>(params, "metric", VALID_COMPARE_METRICS, "sharpe_ratio")
      );
    }
  );

  // In-page K-line & Equity preview state (click any card or row to view right here!)
  const [inspectTarget, setInspectTarget] = useState<InspectTarget | null>(null);
  const [inspectResult, setInspectResult] = useState<BacktestRunResponse | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [previewTab, setPreviewTab] = useState<"kline" | "equity">("kline");
  const inspectCacheRef = useRef<Map<string, BacktestRunResponse>>(new Map());
  const inspectSeqRef = useRef(0);
  const previewCardRef = useRef<HTMLDivElement | null>(null);

  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (strategies.length > 0 && selectedStrategies.length === 0) {
      setSelectedStrategies(
        strategies.filter((s) => s.supports_grid !== false).map((s) => s.type)
      );
    }
  }, [strategies, selectedStrategies.length]);

  useEffect(() => {
    if (strategies.length > 0 && Object.keys(pickedParams).length === 0) {
      setPickedParams(buildDefaultStrategyParams(strategies, pickedStrategy));
    }
  }, [strategies, pickedStrategy, pickedParams]);

  const activePickedMeta = useMemo(
    () => strategies.find((s) => s.type === pickedStrategy) ?? strategies[0],
    [strategies, pickedStrategy]
  );

  const strategySelectOptions = useMemo<SelectOption<string>[]>(() => {
    return strategies
      .filter((s) => s.supports_grid !== false)
      .map((s) => ({
        value: s.type,
        label: s.display_name,
        hint: s.category === "macro" ? "宏观" : s.category === "volume_price" ? "量价" : "经典",
        help: getStrategyHelp(s.type, s.display_name, s.description),
      }));
  }, [strategies]);

  const getSymbolName = (sym: string) => symbolNames?.[sym.trim().toUpperCase()] ?? "";

  const toggleStrategy = (stType: string) => {
    setSelectedStrategies((prev) =>
      prev.includes(stType) ? prev.filter((x) => x !== stType) : [...prev, stType]
    );
  };

  const loadInlinePreview = useCallback(
    async (target: InspectTarget, scrollToChart = false) => {
      setInspectTarget(target);
      setInspectError(null);
      if (scrollToChart) {
        window.requestAnimationFrame(() => {
          previewCardRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
      }

      const cacheKey = [
        target.symbol,
        target.period,
        target.strategyType,
        JSON.stringify(target.params),
        daysPreset,
        startDate,
        endDate,
        adjust,
        session,
        capital,
        positionPct,
        cashYield,
        slippageBps,
      ].join("|");

      const cached = inspectCacheRef.current.get(cacheKey);
      if (cached) {
        setInspectResult(cached);
        setInspectLoading(false);
        return;
      }

      const seq = ++inspectSeqRef.current;
      setInspectLoading(true);
      try {
        const windowQuery = resolveTimeWindowQuery(daysPreset, startDate, endDate);
        const res = await api.runBacktest({
          symbol: target.symbol,
          period: target.period,
          strategy_type: target.strategyType,
          params: target.params,
          start: windowQuery.start,
          end: windowQuery.end,
          days: windowQuery.days,
          capital,
          position_pct: positionPct,
          slippage_bps: slippageBps,
          cash_yield_annual: cashYield,
          adjust,
          session,
          auto_sync: false,
          ai_model: target.strategyType === "ai_fusion" ? (aiStatus?.model ?? null) : null,
          ai_thinking_level:
            target.strategyType === "ai_fusion" ? (aiStatus?.thinking_level ?? null) : null,
        });
        if (inspectSeqRef.current !== seq) return;
        inspectCacheRef.current.set(cacheKey, res);
        setInspectResult(res);
      } catch (err) {
        if (inspectSeqRef.current !== seq) return;
        setInspectError(err instanceof Error ? err.message : String(err));
      } finally {
        if (inspectSeqRef.current === seq) {
          setInspectLoading(false);
        }
      }
    },
    [
      daysPreset,
      startDate,
      endDate,
      adjust,
      session,
      capital,
      positionPct,
      cashYield,
      slippageBps,
      aiStatus?.model,
      aiStatus?.thinking_level,
    ]
  );

  const runStrategyCompare = async () => {
    const sym = targetSymbol.trim().toUpperCase();
    if (!sym) return;
    if (selectedStrategies.length === 0) {
      setError("请至少勾选 1 个策略参与横向对比。");
      return;
    }
    const windowQuery = resolveTimeWindowQuery(daysPreset, startDate, endDate);
    if (!windowQuery.valid) {
      setError("自定义区间请先选择起始日期。");
      return;
    }
    setStratLoading(true);
    setError(null);
    inspectCacheRef.current.clear();
    try {
      const res = await api.compareStrategies({
        symbol: sym,
        period,
        strategy_types: selectedStrategies,
        metric: compareMetric,
        start: windowQuery.start,
        end: windowQuery.end,
        days: windowQuery.days,
        capital,
        position_pct: positionPct,
        slippage_bps: slippageBps,
        cash_yield_annual: cashYield,
        adjust,
        session,
        auto_sync: autoSync,
        ai_model: aiStatus?.model ?? null,
        ai_thinking_level: aiStatus?.thinking_level ?? null,
      });
      setStratResult(res);
      recordRecentSymbol(sym, getSymbolName(sym));
      if (res.sync_info?.synced) onDataChanged?.();
      const sorted = sortByCompareMetric(res.results, compareMetric);
      if (sorted.length > 0) {
        const top = sorted[0];
        void loadInlinePreview({
          key: `strat:${top.strategy_type}`,
          symbol: res.symbol,
          period: res.period,
          strategyType: top.strategy_type,
          strategyLabel: top.display_name,
          params: top.params,
        });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setStratLoading(false);
    }
  };

  const runBatchCompare = async () => {
    let targets = compareSymbols;
    if (targets.length === 0) {
      const cached = Array.from(
        new Set(cacheItems.filter((c) => c.period === period).map((c) => c.symbol))
      );
      targets =
        cached.length > 0
          ? cached
          : universeSymbols.length > 0
          ? universeSymbols.map((u) => u.symbol)
          : [targetSymbol.trim().toUpperCase()];
      if (targets.length > 0) setCompareSymbols(targets);
    }
    if (targets.length === 0) {
      setError("请先添加至少 1 只待对比标的。");
      return;
    }
    const windowQuery = resolveTimeWindowQuery(daysPreset, startDate, endDate);
    if (!windowQuery.valid) {
      setError("自定义区间请先选择起始日期。");
      return;
    }
    setBatchLoading(true);
    setError(null);
    inspectCacheRef.current.clear();
    try {
      const res = await api.runBacktestBatch({
        symbols: targets,
        period,
        strategy_type: pickedStrategy,
        params: pickedParams,
        metric: compareMetric,
        start: windowQuery.start,
        end: windowQuery.end,
        days: windowQuery.days,
        capital,
        position_pct: positionPct,
        slippage_bps: slippageBps,
        cash_yield_annual: cashYield,
        adjust,
        session,
        auto_sync: autoSync,
      });
      setBatchResult(res);
      if (res.synced_symbols && res.synced_symbols.length > 0) onDataChanged?.();
      const sorted = sortByCompareMetric(res.results, compareMetric);
      if (sorted.length > 0) {
        const top = sorted[0];
        const meta = strategies.find((s) => s.type === res.strategy_type);
        void loadInlinePreview({
          key: `sym:${top.symbol}`,
          symbol: top.symbol,
          period: top.period,
          strategyType: res.strategy_type,
          strategyLabel: meta?.display_name ?? res.strategy_type,
          params: res.params,
        });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBatchLoading(false);
    }
  };

  const rankedStrategies = useMemo(
    () => (stratResult ? sortByCompareMetric(stratResult.results, compareMetric) : []),
    [stratResult, compareMetric]
  );

  const rankedSymbols = useMemo(
    () => (batchResult ? sortByCompareMetric(batchResult.results, compareMetric) : []),
    [batchResult, compareMetric]
  );

  // When switching between the two modes, automatically sync the in-page K-line to that mode's top result if present
  useEffect(() => {
    if (mode === "strategies" && rankedStrategies.length > 0 && stratResult) {
      if (!inspectTarget?.key.startsWith("strat:")) {
        const top = rankedStrategies[0];
        void loadInlinePreview({
          key: `strat:${top.strategy_type}`,
          symbol: stratResult.symbol,
          period: stratResult.period,
          strategyType: top.strategy_type,
          strategyLabel: top.display_name,
          params: top.params,
        });
      }
    } else if (mode === "symbols" && rankedSymbols.length > 0 && batchResult) {
      if (!inspectTarget?.key.startsWith("sym:")) {
        const top = rankedSymbols[0];
        const meta = strategies.find((s) => s.type === batchResult.strategy_type);
        void loadInlinePreview({
          key: `sym:${top.symbol}`,
          symbol: top.symbol,
          period: top.period,
          strategyType: batchResult.strategy_type,
          strategyLabel: meta?.display_name ?? batchResult.strategy_type,
          params: batchResult.params,
        });
      }
    }
  }, [mode, rankedStrategies, rankedSymbols, stratResult, batchResult, strategies, inspectTarget?.key, loadInlinePreview]);

  const metricLabel =
    COMPARE_METRIC_OPTIONS.find((m) => m.value === compareMetric)?.label ?? "夏普比率";

  const chartOption = useMemo<EChartsOption | null>(() => {
    const isStrat = mode === "strategies";
    const rows = isStrat ? rankedStrategies : rankedSymbols;
    if (rows.length === 0) return null;

    const reversed = rows.toReversed();
    const labels = reversed.map((r) =>
      isStrat
        ? (r as (typeof rankedStrategies)[number]).display_name
        : `${r.symbol}${getSymbolName(r.symbol) ? ` ${getSymbolName(r.symbol)}` : ""}`
    );
    const values = reversed.map((r) => {
      const raw = Number(r[compareMetric] ?? 0);
      return compareMetric === "max_drawdown_pct" ? -Math.abs(raw) : raw;
    });

    return {
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "#0f172a",
        borderColor: "#334155",
        textStyle: { color: "#e2e8f0", fontSize: 12 },
      },
      grid: { left: 14, right: 32, top: 12, bottom: 20, containLabel: true },
      xAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(148,163,184,0.1)" } },
        axisLabel: { color: "#94a3b8", fontSize: 11 },
      },
      yAxis: {
        type: "category",
        data: labels,
        axisLine: { lineStyle: { color: "rgba(148,163,184,0.2)" } },
        axisLabel: { color: "#cbd5e1", fontSize: 11 },
      },
      series: [
        {
          name: metricLabel,
          type: "bar",
          barMaxWidth: 22,
          data: values.map((v) => ({
            value: Number(v.toFixed(2)),
            itemStyle: {
              borderRadius: v >= 0 ? [0, 5, 5, 0] : [5, 0, 0, 5],
              color:
                compareMetric === "max_drawdown_pct"
                  ? "#f59e0b"
                  : v >= 0
                  ? "#10b981"
                  : "#f43f5e",
            },
          })),
          label: {
            show: true,
            position: "right",
            color: "#e2e8f0",
            fontSize: 11,
            formatter: (p) => {
              const v = Number(p.value ?? 0);
              if (
                compareMetric === "total_return_pct" ||
                compareMetric === "alpha_pct" ||
                compareMetric === "win_rate_pct" ||
                compareMetric === "max_drawdown_pct"
              ) {
                return `${v >= 0 && compareMetric !== "win_rate_pct" ? "+" : ""}${v.toFixed(2)}%`;
              }
              return v.toFixed(2);
            },
          },
        },
      ],
    };
  }, [mode, rankedStrategies, rankedSymbols, compareMetric, metricLabel, symbolNames]);

  const podiumRows = mode === "strategies" ? rankedStrategies.slice(0, 3) : rankedSymbols.slice(0, 3);
  const activeModeHasResults = mode === "strategies" ? rankedStrategies.length > 0 : rankedSymbols.length > 0;

  return (
    <div className="space-y-5">
      {/* Top Mode Switcher Banner */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3.5">
          <div className="inline-flex rounded-xl bg-slate-950/90 p-1 border border-slate-800">
            <button
              type="button"
              onClick={() => {
                setMode("strategies");
                setError(null);
              }}
              className={`inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-semibold transition cursor-pointer ${
                mode === "strategies"
                  ? "bg-amber-500/20 text-amber-200 ring-1 ring-amber-400/40"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Trophy className="w-3.5 h-3.5" />
              同股比策略 · 找最优策略
            </button>
            <button
              type="button"
              onClick={() => {
                setMode("symbols");
                setError(null);
              }}
              className={`inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-semibold transition cursor-pointer ${
                mode === "symbols"
                  ? "bg-cyan-500/20 text-cyan-200 ring-1 ring-cyan-400/40"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Layers className="w-3.5 h-3.5" />
              同策略比股票 · 选最优标的
            </button>
          </div>

          <div className="flex items-center gap-2">
            <span className="text-[11px] text-slate-400">排榜依据</span>
            <Select
              value={compareMetric}
              options={COMPARE_METRIC_OPTIONS}
              onChange={setCompareMetric}
              buttonClassName="px-3 py-1.5 text-xs"
              align="right"
              ariaLabel="排榜依据"
            />
          </div>
        </div>

        {/* Shared Backtest Scope Row */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5">
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">K 线周期</label>
            <Select
              value={period}
              options={BACKTEST_PERIOD_OPTIONS}
              onChange={(v) => setPref("period", v)}
              buttonClassName="px-2.5 py-1.5 font-mono-num"
              ariaLabel="K 线周期"
            />
          </div>
          <TimeWindowSelect
            label="回测窗口"
            labelClassName="block text-[10px] text-slate-400 mb-1"
            value={daysPreset}
            options={DAYS_OPTIONS}
            onChange={(v) => setPref("daysPreset", v)}
            ariaLabel="回测窗口"
          />
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">复权口径</label>
            <Select
              value={adjust}
              options={BACKTEST_ADJUST_OPTIONS}
              onChange={(v) => setPref("adjust", v)}
              buttonClassName="px-2.5 py-1.5"
              ariaLabel="复权口径"
            />
          </div>
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">交易时段</label>
            <Select
              value={session}
              options={BACKTEST_SESSION_OPTIONS}
              onChange={(v) => setPref("session", v)}
              buttonClassName="px-2.5 py-1.5"
              ariaLabel="交易时段"
            />
          </div>
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">初始资金</label>
            <NumberInput
              min={1000}
              step={10000}
              fallback={100000}
              value={capital}
              onChange={(v) => setPref("capital", v)}
              ariaLabel="初始资金"
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
          </div>
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">单边滑点 (bps)</label>
            <NumberInput
              min={0}
              max={100}
              step={0.5}
              fallback={0}
              value={slippageBps}
              onChange={(v) => setPref("slippageBps", v)}
              ariaLabel="单边滑点 (bps)"
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
          </div>
          <div>
            <label
              className="block text-[10px] text-slate-400 mb-1"
              title="单次建仓/目标仓位可动用的最大资金比例（10%~100%，默认 99.5%）"
            >
              可用资金上限 (%)
            </label>
            <NumberInput
              min={10}
              max={100}
              step={0.5}
              fallback={99.5}
              value={Number((positionPct * 100).toFixed(2))}
              onChange={(v) => setPref("positionPct", Math.round(v * 100) / 10000)}
              ariaLabel="可用资金上限 (%)"
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
          </div>
          <div>
            <label className="block text-[10px] text-slate-400 mb-1">空仓闲置收益</label>
            <Select
              value={String(cashYield)}
              options={BACKTEST_CASH_YIELD_OPTIONS}
              onChange={(v) => setPref("cashYield", Number(v))}
              buttonClassName="px-2.5 py-1.5"
              ariaLabel="空仓闲置收益"
            />
          </div>
        </div>

        <CustomDateRangeRow
          visible={daysPreset === "custom"}
          layout="bar"
          label="自定义回测区间"
          startDate={startDate}
          endDate={endDate}
          onChange={(s, e) => updatePrefs({ startDate: s, endDate: e })}
          hint="支持日历独立选起/止日，或在 K 线预览图点「框选区间」/ Shift+拖拽"
        />

        {/* Mode-Specific Control Panel */}
        {mode === "strategies" ? (
          <div className="rounded-xl border border-slate-800/80 bg-slate-900/45 p-3.5 space-y-3">
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-end">
              <div className="lg:col-span-5">
                <label className="block text-[11px] font-medium text-slate-400 mb-1">
                  目标标的（同 1 份 K 线零重复 IO 对比以下全部策略）
                </label>
                <SymbolInput
                  value={targetSymbol}
                  symbolName={getSymbolName(targetSymbol)}
                  onChange={setTargetSymbol}
                  onSelectItem={(item) => {
                    if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                    recordRecentSymbol(item.symbol, item.name);
                  }}
                  onCatalogSynced={onDataChanged}
                />
                <RecentSymbolChips
                  items={recentSymbols}
                  activeSymbol={targetSymbol}
                  symbolNames={symbolNames}
                  onSelect={(sym) => {
                    setTargetSymbol(sym);
                    recordRecentSymbol(sym, getSymbolName(sym));
                  }}
                  onRemove={removeRecentSymbol}
                  compact
                  className="mt-1.5"
                />
              </div>
              <div className="lg:col-span-4 flex flex-wrap items-center gap-2 text-[11px] pb-1">
                <button
                  type="button"
                  onClick={() =>
                    setSelectedStrategies(
                      strategies.filter((s) => s.supports_grid !== false).map((s) => s.type)
                    )
                  }
                  className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
                >
                  全选量化
                </button>
                <span className="text-slate-700">·</span>
                <button
                  type="button"
                  onClick={() =>
                    setSelectedStrategies(
                      strategies.filter((s) => s.category === "volume_price").map((s) => s.type)
                    )
                  }
                  className="text-emerald-400 hover:text-emerald-300 cursor-pointer"
                >
                  仅量价策略
                </button>
                <span className="text-slate-700">·</span>
                <button
                  type="button"
                  onClick={() => setSelectedStrategies(strategies.map((s) => s.type))}
                  className="inline-flex items-center gap-0.5 text-indigo-300 hover:text-indigo-200 cursor-pointer"
                >
                  <Sparkles className="w-3 h-3" />
                  全选含 AI
                </button>
                <label className="ml-auto inline-flex items-center gap-1.5 text-slate-400 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoSync}
                    onChange={(e) => setPref("autoSync", e.target.checked)}
                    className="h-3.5 w-3.5 accent-cyan-400 rounded cursor-pointer"
                  />
                  缺失自动拉取
                </label>
              </div>
              <div className="lg:col-span-3">
                <button
                  type="button"
                  disabled={stratLoading || selectedStrategies.length === 0}
                  onClick={() => void runStrategyCompare()}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-amber-500 to-orange-500 px-4 py-2 text-xs font-semibold text-slate-950 shadow-lg shadow-amber-500/20 hover:brightness-110 disabled:opacity-50 transition cursor-pointer"
                >
                  {stratLoading ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Trophy className="w-3.5 h-3.5" />
                  )}
                  {stratLoading ? "评估多策略中..." : `开始策略 PK (${selectedStrategies.length})`}
                </button>
              </div>
            </div>

            {/* Strategy Checkboxes with `?` Help */}
            <div className="flex flex-wrap gap-1.5">
              {strategies.map((s) => {
                const picked = selectedStrategies.includes(s.type);
                const isAi = s.category === "ai";
                return (
                  <div
                    key={s.type}
                    className={`inline-flex items-center gap-1 pl-2.5 pr-1.5 py-1 rounded-lg text-[11px] border transition ${
                      picked
                        ? isAi
                          ? "bg-indigo-500/20 text-indigo-200 border-indigo-400/45"
                          : "bg-cyan-500/15 text-cyan-200 border-cyan-500/40"
                        : "bg-slate-950/60 text-slate-400 border-slate-800 hover:text-slate-200 hover:border-slate-700"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => toggleStrategy(s.type)}
                      className="inline-flex items-center gap-1.5 cursor-pointer"
                    >
                      <span
                        className={`inline-flex h-3.5 w-3.5 items-center justify-center rounded border ${
                          picked
                            ? isAi
                              ? "bg-indigo-400/25 border-indigo-400 text-indigo-200"
                              : "bg-cyan-400/25 border-cyan-400 text-cyan-200"
                            : "border-slate-700"
                        }`}
                      >
                        {picked && <Check className="w-2.5 h-2.5" />}
                      </span>
                      {isAi && <Sparkles className="w-3 h-3 text-indigo-300 shrink-0" />}
                      <span>{s.display_name}</span>
                    </button>
                    <HelpPopover entry={getStrategyHelp(s.type, s.display_name, s.description)} />
                  </div>
                );
              })}
            </div>
          </div>
        ) : (
          <div className="rounded-xl border border-slate-800/80 bg-slate-900/45 p-3.5 space-y-3">
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-end">
              <div className="lg:col-span-4">
                <div className="flex items-center gap-1.5 mb-1">
                  <label className="text-[11px] font-medium text-slate-400">统一测试策略</label>
                  {activePickedMeta && (
                    <HelpPopover
                      entry={getStrategyHelp(
                        activePickedMeta.type,
                        activePickedMeta.display_name,
                        activePickedMeta.description
                      )}
                    />
                  )}
                </div>
                <Select
                  value={pickedStrategy}
                  options={strategySelectOptions}
                  onChange={(next) => {
                    setPickedStrategy(next);
                    setPickedParams(buildDefaultStrategyParams(strategies, next));
                  }}
                  ariaLabel="统一测试策略"
                />
              </div>

              <div className="lg:col-span-5 flex flex-wrap items-center gap-2 text-[11px] pb-1">
                <button
                  type="button"
                  onClick={() => {
                    const cached = Array.from(
                      new Set(cacheItems.filter((c) => c.period === period).map((c) => c.symbol))
                    );
                    if (cached.length > 0) setCompareSymbols(cached);
                  }}
                  className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
                >
                  填入同周期已缓存
                </button>
                <span className="text-slate-700">·</span>
                <button
                  type="button"
                  onClick={() => {
                    const uni = universeSymbols.map((u) => u.symbol);
                    if (uni.length > 0) setCompareSymbols(uni);
                  }}
                  className="text-slate-300 hover:text-slate-100 cursor-pointer"
                >
                  填入全部观察池
                </button>
                {compareSymbols.length > 0 && (
                  <>
                    <span className="text-slate-700">·</span>
                    <button
                      type="button"
                      onClick={() => setCompareSymbols([])}
                      className="text-slate-500 hover:text-slate-300 cursor-pointer"
                    >
                      清空 ({compareSymbols.length})
                    </button>
                  </>
                )}
                <label className="ml-auto inline-flex items-center gap-1.5 text-slate-400 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoSync}
                    onChange={(e) => setPref("autoSync", e.target.checked)}
                    className="h-3.5 w-3.5 accent-cyan-400 rounded cursor-pointer"
                  />
                  缺失自动拉取
                </label>
              </div>

              <div className="lg:col-span-3">
                <button
                  type="button"
                  disabled={batchLoading}
                  onClick={() => void runBatchCompare()}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-2 text-xs font-semibold text-slate-950 shadow-lg shadow-cyan-500/20 hover:brightness-110 disabled:opacity-50 transition cursor-pointer"
                >
                  {batchLoading ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Layers className="w-3.5 h-3.5" />
                  )}
                  {batchLoading
                    ? "批量扫描标的中..."
                    : compareSymbols.length > 0
                    ? `对比 ${compareSymbols.length} 只标的`
                    : "扫描同周期缓存标的"}
                </button>
              </div>
            </div>

            <SymbolMultiInput
              symbols={compareSymbols}
              symbolNames={symbolNames}
              onChange={setCompareSymbols}
              onResolveName={onResolveSymbolName}
              onCatalogSynced={onDataChanged}
              placeholder="搜索并添加多只标的（如 苹果 / 英伟达 / 腾讯 / 茅台；留空默认扫描同周期全部本地缓存标的）"
            />
          </div>
        )}
      </div>

      {error && (
        <div className="flex items-start gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
          <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
          <span>{error}</span>
        </div>
      )}

      {/* Top 3 Winner Podium Cards (click to switch in-page K-line immediately!) */}
      {podiumRows.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3.5">
          {podiumRows.map((row, idx) => {
            const isStrat = mode === "strategies";
            const stratRow = row as (typeof rankedStrategies)[number];
            const rowKey = isStrat ? `strat:${stratRow.strategy_type}` : `sym:${row.symbol}`;
            const isInspected = inspectTarget?.key === rowKey;
            const symName = isStrat ? "" : getSymbolName(row.symbol);
            const title = isStrat ? stratRow.display_name : symName || row.symbol;
            const sub = isStrat
              ? stratRow.strategy_type
              : symName
              ? `${row.symbol} · ${row.market}`
              : row.market;
            const badgeStyle = isInspected
              ? "border-cyan-400/70 bg-gradient-to-br from-cyan-500/14 via-[#0d1424] to-[#0d1424] ring-1 ring-cyan-400/30"
              : idx === 0
              ? "border-amber-400/45 bg-gradient-to-br from-amber-500/10 via-[#0d1424] to-[#0d1424]"
              : "border-slate-800/90 bg-[#0d1424] hover:border-slate-700";

            const handleInspectCard = () => {
              const target: InspectTarget = isStrat
                ? {
                    key: rowKey,
                    symbol: stratResult?.symbol ?? targetSymbol,
                    period: stratResult?.period ?? period,
                    strategyType: stratRow.strategy_type,
                    strategyLabel: stratRow.display_name,
                    params: stratRow.params,
                  }
                : {
                    key: rowKey,
                    symbol: row.symbol,
                    period: row.period,
                    strategyType: batchResult?.strategy_type ?? pickedStrategy,
                    strategyLabel:
                      strategies.find((s) => s.type === (batchResult?.strategy_type ?? pickedStrategy))
                        ?.display_name ?? pickedStrategy,
                    params: batchResult?.params ?? pickedParams,
                  };
              void loadInlinePreview(target, true);
            };

            return (
              <div
                key={rowKey}
                onClick={handleInspectCard}
                className={`rounded-xl border p-4 space-y-2.5 transition cursor-pointer ${badgeStyle}`}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-bold font-mono-num ${
                          idx === 0
                            ? "bg-amber-500/25 text-amber-200 border border-amber-400/40"
                            : "bg-slate-800 text-slate-300"
                        }`}
                      >
                        #{idx + 1}
                      </span>
                      <span className="text-sm font-bold text-slate-100 truncate">{title}</span>
                      {isStrat && (
                        <HelpPopover entry={getStrategyHelp(stratRow.strategy_type, stratRow.display_name)} />
                      )}
                    </div>
                    <div className="text-[11px] text-slate-500 mt-0.5 truncate">{sub}</div>
                  </div>
                  <div className="text-right shrink-0">
                    <div className="text-[10px] text-slate-400">{metricLabel}</div>
                    <div className="text-base font-bold font-mono-num text-cyan-300">
                      {formatMetricValue(row, compareMetric)}
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-3 gap-2 pt-1 border-t border-slate-800/70 text-[11px] font-mono-num">
                  <div>
                    <div className="text-slate-500 font-sans text-[10px]">总收益</div>
                    <div className={row.total_return_pct >= 0 ? "text-emerald-400 font-semibold" : "text-rose-400 font-semibold"}>
                      {formatSignedPct(row.total_return_pct)}
                    </div>
                  </div>
                  <div>
                    <div className="text-slate-500 font-sans text-[10px]">最大回撤</div>
                    <div className="text-rose-400">-{row.max_drawdown_pct.toFixed(2)}%</div>
                  </div>
                  <div>
                    <div className="text-slate-500 font-sans text-[10px]">胜率 / 回合</div>
                    <div className="text-slate-200">
                      {row.win_rate_pct.toFixed(0)}% ({row.closed_round_trips})
                    </div>
                  </div>
                </div>

                <div className="flex items-center justify-between pt-0.5 text-[11px]">
                  <span className={isInspected ? "text-cyan-300 font-medium" : "text-slate-400"}>
                    {isInspected ? "● 当前正在下方预览 K 线" : "点击在下方直接看 K 线"}
                  </span>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenInWorkbench(
                        isStrat
                          ? {
                              symbol: stratResult?.symbol ?? targetSymbol,
                              period: stratResult?.period ?? period,
                              strategyType: stratRow.strategy_type,
                              params: stratRow.params,
                            }
                          : {
                              symbol: row.symbol,
                              period: row.period,
                              strategyType: batchResult?.strategy_type ?? pickedStrategy,
                              params: batchResult?.params ?? pickedParams,
                            }
                      );
                    }}
                    className="inline-flex items-center gap-0.5 text-slate-400 hover:text-cyan-300 cursor-pointer"
                  >
                    调参复盘
                    <ArrowUpRight className="w-3 h-3" />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* In-Page Interactive K-Line & Equity Curve Preview (no page jump needed!) */}
      {activeModeHasResults && inspectTarget && (
        <div
          ref={previewCardRef}
          className="rounded-xl border border-cyan-500/30 bg-[#0d1424]/95 p-4 space-y-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <CandlestickChart className="w-4 h-4 text-cyan-400 shrink-0" />
              <span className="text-xs font-semibold text-slate-100">
                当前选中预览：
                <span className="font-mono-num text-cyan-300 ml-1">{inspectTarget.symbol}</span>
                {getSymbolName(inspectTarget.symbol) && (
                  <span className="text-slate-400 font-normal ml-1">
                    {getSymbolName(inspectTarget.symbol)}
                  </span>
                )}
                <span className="text-slate-500 mx-1.5">×</span>
                <span className="text-amber-200">{inspectTarget.strategyLabel}</span>
              </span>
              <HelpPopover entry={getStrategyHelp(inspectTarget.strategyType, inspectTarget.strategyLabel)} />
              {inspectLoading && <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />}
            </div>

            <div className="flex items-center gap-2">
              <div className="inline-flex rounded-lg bg-slate-950 p-0.5 border border-slate-800 text-[11px]">
                <button
                  type="button"
                  onClick={() => setPreviewTab("kline")}
                  className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md font-medium transition cursor-pointer ${
                    previewTab === "kline"
                      ? "bg-slate-800 text-cyan-300"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  <CandlestickChart className="w-3 h-3" />
                  K 线买卖点
                </button>
                <button
                  type="button"
                  onClick={() => setPreviewTab("equity")}
                  className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md font-medium transition cursor-pointer ${
                    previewTab === "equity"
                      ? "bg-slate-800 text-cyan-300"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  <TrendingUp className="w-3 h-3" />
                  净值与回撤
                </button>
              </div>

              <button
                type="button"
                onClick={() =>
                  onOpenInWorkbench({
                    symbol: inspectTarget.symbol,
                    period: inspectTarget.period,
                    strategyType: inspectTarget.strategyType,
                    params: inspectTarget.params,
                  })
                }
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2.5 py-1 text-[11px] text-slate-300 hover:text-cyan-200 hover:border-cyan-500/40 transition cursor-pointer"
              >
                去单标的回测调参
                <ArrowUpRight className="w-3 h-3" />
              </button>
            </div>
          </div>

          {inspectError ? (
            <div className="rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
              {inspectError}
            </div>
          ) : inspectResult ? (
            previewTab === "kline" ? (
              <KlineChart
                symbol={inspectResult.summary.symbol}
                symbolName={getSymbolName(inspectResult.summary.symbol)}
                period={inspectResult.summary.period}
                timezone={inspectResult.summary.timezone}
                bars={inspectResult.bars ?? EMPTY_BARS}
                fills={inspectResult.fills}
                indicators={inspectResult.indicators}
                height={420}
                onSelectDateRange={(s, e) => {
                  updatePrefs({ daysPreset: "custom", startDate: s, endDate: e });
                }}
              />
            ) : (
              <EquityDrawdownChart
                equityCurve={inspectResult.equity_curve}
                initialCapital={inspectResult.summary.initial_capital}
                height={340}
              />
            )
          ) : (
            <div className="h-[360px] flex items-center justify-center gap-2 text-xs text-slate-400 rounded-xl border border-slate-800 bg-[#0b1120]">
              <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
              正在绘制 {inspectTarget.symbol} × {inspectTarget.strategyLabel} 买卖点 K 线图...
            </div>
          )}
        </div>
      )}

      {/* Full-Width Ranking Table (click any row to switch the K-line preview above!) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
        <div className="px-4 py-3 border-b border-slate-800/80 bg-slate-900/40 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-xs font-semibold text-slate-100">
            {mode === "strategies" ? "完整策略横评排行榜" : "完整多标的筛选排行榜"}
          </h3>
          <span className="text-[11px] text-slate-500">
            点击任意行即可直接在上方切换 K 线买卖点图（无需跳转页面）
          </span>
        </div>

        <div className="overflow-x-auto">
          {mode === "strategies" ? (
            rankedStrategies.length === 0 ? (
              <div className="py-14 text-center text-xs text-slate-500">
                {stratLoading
                  ? "正在用同一份历史 K 线并行回测各策略..."
                  : "选择上方目标标的与策略池，点击「开始策略 PK」即可一目了然找出最适配该股票的策略"}
              </div>
            ) : (
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-4 py-2.5">#</th>
                    <th className="px-4 py-2.5">策略名称</th>
                    <th className="px-4 py-2.5 text-right">策略收益</th>
                    <th className="px-4 py-2.5 text-right">买入持有</th>
                    <th className="px-4 py-2.5 text-right">超额 α</th>
                    <th className="px-4 py-2.5 text-right">夏普</th>
                    <th className="px-4 py-2.5 text-right">卡玛</th>
                    <th className="px-4 py-2.5 text-right">最大回撤</th>
                    <th className="px-4 py-2.5 text-right">胜率 (回合)</th>
                    <th className="px-4 py-2.5 text-right">盈亏比 PF</th>
                    <th className="px-4 py-2.5 text-right">摩擦成本</th>
                    <th className="px-4 py-2.5 text-right">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono-num">
                  {rankedStrategies.map((row, idx) => {
                    const rowKey = `strat:${row.strategy_type}`;
                    const isSelected = inspectTarget?.key === rowKey;
                    const inspectThis = () =>
                      void loadInlinePreview(
                        {
                          key: rowKey,
                          symbol: stratResult?.symbol ?? targetSymbol,
                          period: stratResult?.period ?? period,
                          strategyType: row.strategy_type,
                          strategyLabel: row.display_name,
                          params: row.params,
                        },
                        true
                      );

                    return (
                      <tr
                        key={row.strategy_type}
                        onClick={inspectThis}
                        className={`cursor-pointer transition ${
                          isSelected
                            ? "bg-cyan-500/14"
                            : idx === 0
                            ? "bg-amber-500/6 hover:bg-amber-500/12"
                            : "hover:bg-slate-800/45"
                        }`}
                      >
                        <td className="px-4 py-2.5 text-slate-400">#{idx + 1}</td>
                        <td className="px-4 py-2.5 font-sans">
                          <div className="inline-flex items-center gap-1.5">
                            {row.category === "ai" && <Sparkles className="w-3.5 h-3.5 text-indigo-300" />}
                            <span className="font-semibold text-slate-100">{row.display_name}</span>
                            <HelpPopover entry={getStrategyHelp(row.strategy_type, row.display_name)} />
                          </div>
                        </td>
                        <td className={`px-4 py-2.5 text-right font-semibold ${row.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                          {formatSignedPct(row.total_return_pct)}
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-400">
                          {formatSignedPct(row.buy_hold_return_pct)}
                        </td>
                        <td className={`px-4 py-2.5 text-right ${row.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                          {formatSignedPct(row.alpha_pct)}
                        </td>
                        <td className="px-4 py-2.5 text-right text-cyan-300 font-semibold">
                          {row.sharpe_ratio.toFixed(2)}
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-300">{row.calmar_ratio.toFixed(2)}</td>
                        <td className="px-4 py-2.5 text-right text-rose-400">-{row.max_drawdown_pct.toFixed(2)}%</td>
                        <td className="px-4 py-2.5 text-right text-slate-300">
                          {row.win_rate_pct.toFixed(1)}% ({row.closed_round_trips})
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-300">{row.profit_factor.toFixed(2)}</td>
                        <td className="px-4 py-2.5 text-right text-slate-400">
                          {formatMoney(row.total_fees + row.total_slippage, 0)}
                        </td>
                        <td className="px-4 py-2.5 text-right font-sans whitespace-nowrap space-x-2">
                          <span className={`text-xs font-medium ${isSelected ? "text-cyan-300" : "text-slate-400"}`}>
                            {isSelected ? "● 预览中" : "看 K 线"}
                          </span>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              onOpenInWorkbench({
                                symbol: stratResult?.symbol ?? targetSymbol,
                                period: stratResult?.period ?? period,
                                strategyType: row.strategy_type,
                                params: row.params,
                              });
                            }}
                            className="text-slate-500 hover:text-cyan-300 text-xs cursor-pointer"
                            title="跳转到单标的回测页深度调参"
                          >
                            调参↗
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )
          ) : rankedSymbols.length === 0 ? (
            <div className="py-14 text-center text-xs text-slate-500">
              {batchLoading
                ? "正在批量扫描多只标的..."
                : "选择统一策略与待选标的池，点击上方按钮即可横向筛选出最适合该策略的股票"}
            </div>
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">#</th>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">市场</th>
                  <th className="px-4 py-2.5 text-right">K 线数</th>
                  <th className="px-4 py-2.5 text-right">策略收益</th>
                  <th className="px-4 py-2.5 text-right">买入持有</th>
                  <th className="px-4 py-2.5 text-right">超额 α</th>
                  <th className="px-4 py-2.5 text-right">夏普</th>
                  <th className="px-4 py-2.5 text-right">最大回撤</th>
                  <th className="px-4 py-2.5 text-right">胜率 (回合)</th>
                  <th className="px-4 py-2.5 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {rankedSymbols.map((r, idx) => {
                  const rName = getSymbolName(r.symbol);
                  const rowKey = `sym:${r.symbol}`;
                  const isSelected = inspectTarget?.key === rowKey;
                  const stratType = batchResult?.strategy_type ?? pickedStrategy;
                  const stratLabel =
                    strategies.find((s) => s.type === stratType)?.display_name ?? stratType;
                  const inspectThis = () =>
                    void loadInlinePreview(
                      {
                        key: rowKey,
                        symbol: r.symbol,
                        period: r.period,
                        strategyType: stratType,
                        strategyLabel: stratLabel,
                        params: batchResult?.params ?? pickedParams,
                      },
                      true
                    );

                  return (
                    <tr
                      key={r.symbol}
                      onClick={inspectThis}
                      className={`cursor-pointer transition ${
                        isSelected
                          ? "bg-cyan-500/14"
                          : idx === 0
                          ? "bg-emerald-500/6 hover:bg-emerald-500/12"
                          : "hover:bg-slate-800/45"
                      }`}
                    >
                      <td className="px-4 py-2.5 text-slate-400">#{idx + 1}</td>
                      <td className="px-4 py-2.5">
                        {rName ? (
                          <>
                            <div className="font-semibold text-slate-100 font-sans">{rName}</div>
                            <div className="text-[11px] text-slate-500 font-mono-num">{r.symbol}</div>
                          </>
                        ) : (
                          <div className="font-semibold text-slate-100">{r.symbol}</div>
                        )}
                      </td>
                      <td className="px-4 py-2.5">
                        <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(r.market)}`}>
                          {r.market}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-right text-slate-400">{r.bars_count.toLocaleString()}</td>
                      <td className={`px-4 py-2.5 text-right font-semibold ${r.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                        {formatSignedPct(r.total_return_pct)}
                      </td>
                      <td className="px-4 py-2.5 text-right text-slate-400">
                        {formatSignedPct(r.buy_hold_return_pct)}
                      </td>
                      <td className={`px-4 py-2.5 text-right ${r.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                        {formatSignedPct(r.alpha_pct)}
                      </td>
                      <td className="px-4 py-2.5 text-right text-cyan-300 font-semibold">
                        {r.sharpe_ratio.toFixed(2)}
                      </td>
                      <td className="px-4 py-2.5 text-right text-rose-400">-{r.max_drawdown_pct.toFixed(2)}%</td>
                      <td className="px-4 py-2.5 text-right text-slate-300">
                        {r.win_rate_pct.toFixed(1)}% ({r.closed_round_trips})
                      </td>
                      <td className="px-4 py-2.5 text-right font-sans whitespace-nowrap space-x-2">
                        <span className={`text-xs font-medium ${isSelected ? "text-cyan-300" : "text-slate-400"}`}>
                          {isSelected ? "● 预览中" : "看 K 线"}
                        </span>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenInWorkbench({
                              symbol: r.symbol,
                              period: r.period,
                              strategyType: stratType,
                              params: batchResult?.params ?? pickedParams,
                            });
                          }}
                          className="text-slate-500 hover:text-cyan-300 text-xs cursor-pointer"
                          title="跳转到单标的回测页深度调参"
                        >
                          调参↗
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        {mode === "strategies" && stratResult && stratResult.skipped.length > 0 && (
          <div className="border-t border-slate-800/70 px-4 py-2.5 bg-amber-500/8 text-[11px] text-amber-200/90">
            已跳过策略：{stratResult.skipped.map((s) => `${s.strategy_type}（${s.reason}）`).join("；")}
          </div>
        )}
        {mode === "symbols" && batchResult && batchResult.missing_symbols.length > 0 && (
          <div className="border-t border-slate-800/70 px-4 py-2.5 bg-amber-500/8 text-[11px] text-amber-200/90">
            以下标的暂无数据已跳过：{batchResult.missing_symbols.join("、")}
          </div>
        )}
      </div>

      {/* Visual Horizontal Comparison Bar Chart */}
      {chartOption && (
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-2">
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-semibold text-slate-200">
              {mode === "strategies"
                ? `${stratResult?.symbol ?? targetSymbol} 各策略「${metricLabel}」横向对比`
                : `「${activePickedMeta?.display_name ?? pickedStrategy}」各标的「${metricLabel}」横向对比`}
            </h3>
            <span className="text-[11px] text-slate-500 font-mono-num">
              按 {metricLabel} 从高到低排序
            </span>
          </div>
          <EChartBox
            option={chartOption}
            height={Math.max(
              200,
              Math.min(
                420,
                (mode === "strategies" ? rankedStrategies.length : rankedSymbols.length) * 38 + 48
              )
            )}
          />
        </div>
      )}
    </div>
  );
}
