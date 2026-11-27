import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  BarChart3,
  Check,
  CloudDownload,
  ExternalLink,
  Layers,
  Loader2,
  Newspaper,
  Play,
  ShieldAlert,
  Sparkles,
  TrendingUp,
  Trophy,
} from "lucide-react";
import { EquityDrawdownChart } from "../components/charts/EquityDrawdownChart";
import { KlineChart } from "../components/charts/KlineChart";
import { PnlDistributionChart } from "../components/charts/PnlDistributionChart";
import { KpiCard } from "../components/ui/KpiCard";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput, SymbolMultiInput } from "../components/ui/SymbolInput";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  formatMoney,
  formatSignedPct,
  marketBadgeStyle,
  safeExternalUrl,
} from "../lib/api";
import type {
  AdjustMode,
  AiStatus,
  BacktestBatchResponse,
  BacktestCompareStrategiesResponse,
  BacktestRunResponse,
  BacktestSummary,
  BarPoint,
  CacheItem,
  CompareMetric,
  NewsContentItem,
  Period,
  StrategyMeta,
  SyncInfo,
  TradeSessionFilter,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];

interface BacktestWorkbenchProps {
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  strategies: StrategyMeta[];
  aiStatus?: AiStatus | null;
  preset?: WorkbenchPreset | null;
  onPresetConsumed?: () => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

const PERIODS: Period[] = ["1m", "5m", "15m", "30m", "1h", "day", "week", "month"];

const PERIOD_OPTIONS: SelectOption<Period>[] = PERIODS.map((p) => ({ value: p, label: p }));

const ADJUST_OPTIONS: SelectOption<AdjustMode>[] = [
  { value: "forward", label: "动态前复权" },
  { value: "none", label: "原始不复权" },
];

const DAYS_PRESET_OPTIONS: SelectOption<string>[] = [
  { value: "all", label: "全部本地缓存" },
  { value: "7", label: "最近 7 天" },
  { value: "15", label: "最近 15 天" },
  { value: "30", label: "最近 30 天" },
  { value: "90", label: "最近 90 天" },
  { value: "365", label: "最近 1 年", hint: "365 天" },
  { value: "1095", label: "最近 3 年", hint: "1095 天" },
  { value: "2920", label: "最近 8 年", hint: "2920 天" },
  { value: "custom", label: "自定义起止日期" },
];

const SESSION_OPTIONS: SelectOption<TradeSessionFilter>[] = [
  { value: "intraday", label: "常规盘 (Intraday)" },
  { value: "all", label: "全时段 (含盘前盘后)" },
];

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
  return [...rows].sort((a, b) => {
    const va = Number(a[metric] ?? 0);
    const vb = Number(b[metric] ?? 0);
    if (va !== vb) return asc ? va - vb : vb - va;
    if (b.sharpe_ratio !== a.sharpe_ratio) return b.sharpe_ratio - a.sharpe_ratio;
    return b.total_return_pct - a.total_return_pct;
  });
}

function formatMetricBadge(row: BacktestSummary, metric: CompareMetric): string {
  switch (metric) {
    case "total_return_pct":
      return `总收益 ${formatSignedPct(row.total_return_pct)}`;
    case "alpha_pct":
      return `超额 α ${formatSignedPct(row.alpha_pct)}`;
    case "calmar_ratio":
      return `卡玛 ${row.calmar_ratio.toFixed(2)}`;
    case "sortino_ratio":
      return `索提诺 ${row.sortino_ratio.toFixed(2)}`;
    case "win_rate_pct":
      return `胜率 ${row.win_rate_pct.toFixed(1)}%`;
    case "profit_factor":
      return `PF ${row.profit_factor.toFixed(2)}`;
    case "max_drawdown_pct":
      return `最大回撤 -${row.max_drawdown_pct.toFixed(2)}%`;
    default:
      return `夏普 ${row.sharpe_ratio.toFixed(2)}`;
  }
}

function buildDefaultParams(
  strategies: StrategyMeta[],
  strategyType: string,
  overrides?: Record<string, number>
): Record<string, number> {
  const meta = strategies.find((s) => s.type === strategyType);
  if (!meta) return overrides ? { ...overrides } : {};
  const next: Record<string, number> = {};
  for (const spec of meta.params) {
    next[spec.name] = overrides && overrides[spec.name] !== undefined ? overrides[spec.name] : spec.default;
  }
  return next;
}

export function BacktestWorkbench({
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  aiStatus,
  preset,
  onPresetConsumed,
  onResolveSymbolName,
  onDataChanged,
}: BacktestWorkbenchProps) {
  const [symbol, setSymbol] = useState<string>(
    () => preset?.symbol ?? cacheItems[0]?.symbol ?? universeSymbols[0]?.symbol ?? "700.HK"
  );
  const [period, setPeriod] = useState<Period>(() => preset?.period ?? cacheItems[0]?.period ?? "1m");
  const [adjust, setAdjust] = useState<AdjustMode>("forward");
  const [session, setSession] = useState<TradeSessionFilter>("intraday");
  const [daysPreset, setDaysPreset] = useState<string>("all");
  const [startDate, setStartDate] = useState<string>("");
  const [endDate, setEndDate] = useState<string>("");
  const [strategyType, setStrategyType] = useState<string>(
    () => preset?.strategyType ?? strategies[0]?.type ?? "vwap_reversion"
  );
  const [params, setParams] = useState<Record<string, number>>(() =>
    buildDefaultParams(
      strategies,
      preset?.strategyType ?? strategies[0]?.type ?? "vwap_reversion",
      preset?.params
    )
  );
  const [aiModel, setAiModel] = useState<string>(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState<string>(aiStatus?.thinking_level ?? "medium");
  const [capital, setCapital] = useState<number>(100000);
  const [slippageBps, setSlippageBps] = useState<number>(2);
  const [autoSync, setAutoSync] = useState<boolean>(true);

  const hasAutoRunRef = useRef<boolean>(Boolean(preset));
  const lastPresetRef = useRef<WorkbenchPreset | null>(null);
  const runSeqRef = useRef<number>(0);

  const [loading, setLoading] = useState(false);
  const [batchLoading, setBatchLoading] = useState(false);
  const [strategyCompareLoading, setStrategyCompareLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [syncNotice, setSyncNotice] = useState<SyncInfo | null>(null);
  const [result, setResult] = useState<BacktestRunResponse | null>(null);
  const [batchResult, setBatchResult] = useState<BacktestBatchResponse | null>(null);
  const [strategyCompareResult, setStrategyCompareResult] =
    useState<BacktestCompareStrategiesResponse | null>(null);
  const [compareMetric, setCompareMetric] = useState<CompareMetric>("sharpe_ratio");
  const [selectedCompareStrategies, setSelectedCompareStrategies] = useState<string[]>([]);
  const [compareSymbols, setCompareSymbols] = useState<string[]>([]);
  const [tableTab, setTableTab] = useState<
    "roundtrips" | "fills" | "news" | "strategy_compare" | "batch"
  >("roundtrips");
  const [sideFilter, setSideFilter] = useState<"ALL" | "BUY" | "SELL">("ALL");
  const [focusTime, setFocusTime] = useState<number | null>(null);
  const [selectedRowKey, setSelectedRowKey] = useState<string | null>(null);
  const comparisonPanelRef = useRef<HTMLDivElement | null>(null);

  const [symbolNews, setSymbolNews] = useState<NewsContentItem[]>([]);
  const [newsLoadedFor, setNewsLoadedFor] = useState<string>("");
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsError, setNewsError] = useState<string | null>(null);

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  // Initialize default strategy comparison list (all deterministic built-in strategies)
  useEffect(() => {
    if (strategies.length > 0 && selectedCompareStrategies.length === 0) {
      setSelectedCompareStrategies(
        strategies.filter((s) => s.supports_grid !== false).map((s) => s.type)
      );
    }
  }, [strategies, selectedCompareStrategies.length]);

  const strategyGroups = useMemo(() => {
    return {
      volume_price: strategies.filter((s) => s.category === "volume_price"),
      ai: strategies.filter((s) => s.category === "ai"),
      classic: strategies.filter((s) => !s.category || s.category === "classic"),
    };
  }, [strategies]);

  const loadSymbolNews = async (targetSym: string) => {
    const sym = targetSym.trim().toUpperCase();
    if (!sym) return;
    setNewsLoading(true);
    setNewsError(null);
    try {
      const res = await api.getNews({ symbol: sym, limit: 20, include_topics: false, include_temps: false });
      setSymbolNews(res.news);
      setNewsLoadedFor(sym);
    } catch (err) {
      setNewsError(err instanceof Error ? err.message : String(err));
    } finally {
      setNewsLoading(false);
    }
  };

  useEffect(() => {
    const activeSym = result?.summary.symbol ?? symbol;
    if (tableTab === "news" && activeSym && newsLoadedFor !== activeSym) {
      void loadSymbolNews(activeSym);
    }
  }, [tableTab, result?.summary.symbol, symbol, newsLoadedFor]);

  const activeStrategy = useMemo(
    () => strategies.find((s) => s.type === strategyType) ?? strategies[0],
    [strategies, strategyType]
  );

  const getSymbolName = (sym: string): string => {
    const key = sym.trim().toUpperCase();
    return symbolNames?.[key] ?? "";
  };

  const quickSymbolChoices = useMemo(() => {
    const map = new Map<string, { symbol: string; name: string; cachedBars: number; period: Period }>();
    for (const c of cacheItems) {
      const prev = map.get(c.symbol);
      if (!prev || c.period === period) {
        map.set(c.symbol, {
          symbol: c.symbol,
          name: c.name || symbolNames?.[c.symbol.toUpperCase()] || "",
          cachedBars: c.bar_count,
          period: c.period,
        });
      }
    }
    for (const u of universeSymbols) {
      if (!map.has(u.symbol)) {
        map.set(u.symbol, {
          symbol: u.symbol,
          name: u.name || symbolNames?.[u.symbol.toUpperCase()] || "",
          cachedBars: 0,
          period: "1m",
        });
      }
    }
    return Array.from(map.values());
  }, [cacheItems, universeSymbols, symbolNames, period]);

  const currentSymbolName = getSymbolName(symbol);

  const executeBacktest = async (override?: {
    symbol?: string;
    period?: Period;
    strategyType?: string;
    params?: Record<string, number>;
    focusTime?: number;
  }) => {
    const sym = (override?.symbol ?? symbol).trim().toUpperCase();
    const per = override?.period ?? period;
    const stType = override?.strategyType ?? strategyType;
    const stParams = override?.params ?? params;

    if (!sym) return;
    const seq = ++runSeqRef.current;
    setLoading(true);
    setError(null);
    setSyncNotice(null);
    try {
      const daysVal =
        daysPreset === "all" || daysPreset === "custom" ? null : Number(daysPreset);
      const data = await api.runBacktest({
        symbol: sym,
        period: per,
        strategy_type: stType,
        params: stParams,
        start: daysPreset === "custom" && startDate ? startDate : null,
        end: daysPreset === "custom" && endDate ? endDate : null,
        days: daysVal,
        capital,
        slippage_bps: slippageBps,
        adjust,
        session,
        auto_sync: autoSync,
        ai_model: stType === "ai_fusion" && aiModel ? aiModel : null,
        ai_thinking_level: stType === "ai_fusion" && aiThinking ? aiThinking : null,
      });
      if (runSeqRef.current !== seq) return;
      setResult(data);
      if (data.sync_info?.synced) {
        setSyncNotice(data.sync_info);
        onDataChanged?.();
      }
      if (override?.focusTime) {
        setFocusTime(override.focusTime);
      } else {
        setFocusTime(null);
      }
      if (tableTab === "batch" || tableTab === "strategy_compare") setTableTab("roundtrips");
    } catch (err) {
      if (runSeqRef.current !== seq) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (runSeqRef.current === seq) {
        setLoading(false);
      }
    }
  };

  // Sync default strategy params when switching strategy type or once strategies metadata loads
  useEffect(() => {
    if (!activeStrategy) return;
    setParams((prev) => buildDefaultParams(strategies, activeStrategy.type, prev));
  }, [activeStrategy?.type, strategies]);

  // Handle incoming cross-page preset (e.g. from News & AI, Grid Optimizer, Cache, or Live Monitor)
  useEffect(() => {
    if (!preset || lastPresetRef.current === preset) return;
    lastPresetRef.current = preset;
    hasAutoRunRef.current = true;

    const targetSymbol = preset.symbol.trim().toUpperCase();
    const targetPeriod = preset.period;
    const targetStrategyType = preset.strategyType ?? strategyType;
    const targetParams = preset.params
      ? buildDefaultParams(strategies, targetStrategyType, preset.params)
      : preset.strategyType
      ? buildDefaultParams(strategies, targetStrategyType)
      : Object.keys(params).length > 0
      ? params
      : buildDefaultParams(strategies, targetStrategyType);

    setSymbol(targetSymbol);
    setPeriod(targetPeriod);
    if (preset.strategyType) setStrategyType(targetStrategyType);
    setParams(targetParams);

    void executeBacktest({
      symbol: targetSymbol,
      period: targetPeriod,
      strategyType: targetStrategyType,
      params: targetParams,
      focusTime: preset.focusTime,
    });
    onPresetConsumed?.();
  }, [preset]);

  // Auto-run once on initial load if cache has data and no preset/result yet
  useEffect(() => {
    if (!hasAutoRunRef.current && !preset && cacheItems.length > 0 && strategies.length > 0) {
      hasAutoRunRef.current = true;
      const first = cacheItems[0];
      const strat = strategies[0];
      const defParams = buildDefaultParams(strategies, strat.type);
      setSymbol(first.symbol);
      setPeriod(first.period);
      setStrategyType(strat.type);
      setParams(defParams);
      void executeBacktest({
        symbol: first.symbol,
        period: first.period,
        strategyType: strat.type,
        params: defParams,
      });
    }
  }, [preset, cacheItems, strategies]);

  const scrollToComparison = () => {
    window.requestAnimationFrame(() => {
      comparisonPanelRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  };

  const executeStrategyCompare = async (overrideStrategies?: string[]) => {
    const sym = symbol.trim().toUpperCase();
    if (!sym) return;
    const picked =
      overrideStrategies && overrideStrategies.length > 0
        ? overrideStrategies
        : selectedCompareStrategies.length > 0
        ? selectedCompareStrategies
        : strategies.filter((s) => s.supports_grid !== false).map((s) => s.type);
    if (picked.length === 0) {
      setError("请至少选择一个策略进行横向对比。");
      return;
    }
    setStrategyCompareLoading(true);
    setError(null);
    setTableTab("strategy_compare");
    scrollToComparison();
    try {
      const daysVal =
        daysPreset === "all" || daysPreset === "custom" ? null : Number(daysPreset);
      const res = await api.compareStrategies({
        symbol: sym,
        period,
        strategy_types: picked,
        params_by_strategy: Object.keys(params).length > 0 ? { [strategyType]: params } : {},
        metric: compareMetric,
        start: daysPreset === "custom" && startDate ? startDate : null,
        end: daysPreset === "custom" && endDate ? endDate : null,
        days: daysVal,
        capital,
        slippage_bps: slippageBps,
        adjust,
        session,
        auto_sync: autoSync,
        ai_model: aiModel || null,
        ai_thinking_level: aiThinking || null,
      });
      setStrategyCompareResult(res);
      if (res.sync_info?.synced) {
        setSyncNotice(res.sync_info);
        onDataChanged?.();
      }
      setTableTab("strategy_compare");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setStrategyCompareLoading(false);
    }
  };

  const getDefaultCompareSymbols = (): string[] => {
    const cachedSyms = Array.from(
      new Set(cacheItems.filter((c) => c.period === period).map((c) => c.symbol))
    );
    const uniSyms = universeSymbols.map((u) => u.symbol);
    if (cachedSyms.length > 0) return cachedSyms;
    if (uniSyms.length > 0) return uniSyms;
    return symbol.trim() ? [symbol.trim().toUpperCase()] : [];
  };

  const executeBatchCompare = async (overrideSymbols?: string[]) => {
    const explicit = overrideSymbols ?? compareSymbols;
    const targets = explicit.length > 0 ? explicit : getDefaultCompareSymbols();
    if (targets.length === 0) {
      setError("请至少选择一个标的进行横向对比。");
      return;
    }
    if (compareSymbols.length === 0) {
      setCompareSymbols(targets);
    }
    setBatchLoading(true);
    setError(null);
    setTableTab("batch");
    scrollToComparison();
    try {
      const daysVal =
        daysPreset === "all" || daysPreset === "custom" ? null : Number(daysPreset);
      const res = await api.runBacktestBatch({
        symbols: targets,
        period,
        strategy_type: strategyType,
        params,
        metric: compareMetric,
        start: daysPreset === "custom" && startDate ? startDate : null,
        end: daysPreset === "custom" && endDate ? endDate : null,
        days: daysVal,
        capital,
        slippage_bps: slippageBps,
        adjust,
        session,
        auto_sync: autoSync,
      });
      setBatchResult(res);
      if (res.synced_symbols && res.synced_symbols.length > 0) {
        onDataChanged?.();
      }
      setTableTab("batch");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBatchLoading(false);
    }
  };

  const toggleCompareStrategy = (stType: string) => {
    setSelectedCompareStrategies((prev) =>
      prev.includes(stType) ? prev.filter((x) => x !== stType) : [...prev, stType]
    );
  };

  const rankedStrategyRows = useMemo(() => {
    if (!strategyCompareResult) return [];
    return sortByCompareMetric(strategyCompareResult.results, compareMetric);
  }, [strategyCompareResult, compareMetric]);

  const rankedBatchRows = useMemo(() => {
    if (!batchResult) return [];
    return sortByCompareMetric(batchResult.results, compareMetric);
  }, [batchResult, compareMetric]);

  const compareMetricLabel =
    COMPARE_METRIC_OPTIONS.find((m) => m.value === compareMetric)?.label ?? "夏普比率";

  const filteredFills = useMemo(() => {
    if (!result) return [];
    if (sideFilter === "ALL") return result.fills;
    return result.fills.filter((f) => f.side === sideFilter);
  }, [result, sideFilter]);

  const summary = result?.summary;

  return (
    <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
      {/* Left Control Rail */}
      <aside className="xl:col-span-3 rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-4 xl:sticky xl:top-20">
        <div className="flex items-center justify-between border-b border-slate-800/80 pb-3">
          <div className="flex items-center gap-2">
            <SlidersIcon />
            <h2 className="text-sm font-semibold text-slate-100">回测参数配置</h2>
          </div>
          <span className="text-[11px] text-slate-500">本地 DuckDB 零请求</span>
        </div>

        {/* Symbol & Period */}
        <div className="space-y-2.5">
          <div>
            <label className="block text-[11px] font-medium text-slate-400 mb-1">标的（支持按代码 / 名称搜索补全）</label>
            <SymbolInput
              value={symbol}
              symbolName={currentSymbolName}
              onChange={setSymbol}
              onSelectItem={(item) => {
                if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                if (item.cached && item.cached_period) setPeriod(item.cached_period);
              }}
              onCatalogSynced={onDataChanged}
              placeholder="输入代码或名称，如 工业富联 / 中际旭创 / AMD"
            />
            {quickSymbolChoices.length > 0 && (
              <div className="flex flex-wrap gap-1.5 mt-1.5">
                {quickSymbolChoices.slice(0, 8).map((item) => (
                  <button
                    key={item.symbol}
                    type="button"
                    onClick={() => {
                      setSymbol(item.symbol);
                      if (item.cachedBars > 0) setPeriod(item.period);
                    }}
                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-mono-num border transition cursor-pointer ${
                      symbol === item.symbol
                        ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/40"
                        : "bg-slate-900/70 text-slate-300 border-slate-800 hover:text-slate-100 hover:border-slate-700"
                    }`}
                  >
                    <span>{item.symbol}</span>
                    {item.name && (
                      <span
                        className={`font-sans ${
                          symbol === item.symbol ? "text-cyan-300/85" : "text-slate-500"
                        }`}
                      >
                        {item.name}
                      </span>
                    )}
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">K 线周期</label>
              <Select
                value={period}
                options={PERIOD_OPTIONS}
                onChange={setPeriod}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="K 线周期"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">复权口径</label>
              <Select
                value={adjust}
                options={ADJUST_OPTIONS}
                onChange={setAdjust}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="复权口径"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">回测窗口</label>
              <Select
                value={daysPreset}
                options={DAYS_PRESET_OPTIONS}
                onChange={setDaysPreset}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="回测窗口"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">交易时段</label>
              <Select
                value={session}
                options={SESSION_OPTIONS}
                onChange={setSession}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="交易时段"
              />
            </div>
          </div>

          {daysPreset === "custom" && (
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">起始日期</label>
                <input
                  type="date"
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2 py-1.5 text-xs text-slate-100 font-mono-num"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">结束日期</label>
                <input
                  type="date"
                  value={endDate}
                  onChange={(e) => setEndDate(e.target.value)}
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2 py-1.5 text-xs text-slate-100 font-mono-num"
                />
              </div>
            </div>
          )}
        </div>

        {/* Strategy & Dynamic Params */}
        <div className="border-t border-slate-800/80 pt-3.5 space-y-2.5">
          <div>
            <div className="flex items-center justify-between mb-1">
              <label className="text-[11px] font-medium text-slate-400">策略模板</label>
              {activeStrategy?.category && (
                <span
                  className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium border ${
                    activeStrategy.category === "volume_price"
                      ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                      : activeStrategy.category === "ai"
                      ? "bg-indigo-500/15 text-indigo-300 border-indigo-500/35"
                      : "bg-slate-800 text-slate-400 border-slate-700"
                  }`}
                >
                  {activeStrategy.category === "ai" && <Sparkles className="w-3 h-3 shrink-0" />}
                  {activeStrategy.category === "volume_price"
                    ? "量价结合"
                    : activeStrategy.category === "ai"
                    ? "AI 融合"
                    : "经典技术"}
                </span>
              )}
            </div>
            <Select
              value={strategyType}
              options={[
                ...strategyGroups.volume_price.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: "量价",
                })),
                ...strategyGroups.ai.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  icon: <Sparkles className="w-3.5 h-3.5 text-indigo-300 shrink-0" />,
                  hint: "AI",
                })),
                ...strategyGroups.classic.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: "经典",
                })),
              ]}
              onChange={(nextType) => {
                setStrategyType(nextType);
                const meta = strategies.find((s) => s.type === nextType);
                if (meta) {
                  const defaults: Record<string, number> = {};
                  for (const spec of meta.params) defaults[spec.name] = spec.default;
                  setParams(defaults);
                }
              }}
              ariaLabel="策略模板"
            />
            {activeStrategy?.description && (
              <p className="mt-1.5 text-[11px] leading-relaxed text-slate-500">
                {activeStrategy.description}
              </p>
            )}
          </div>

          {strategyType === "ai_fusion" && (
            <div className="rounded-lg border border-indigo-500/30 bg-indigo-500/8 p-2.5 space-y-2">
              <div className="flex items-center justify-between text-[11px]">
                <span className="inline-flex items-center gap-1 font-semibold text-indigo-300">
                  <Sparkles className="w-3.5 h-3.5" />
                  {aiStatus?.provider_label ?? "AI 引擎"}
                </span>
                <span className={aiStatus?.configured ? "text-emerald-400" : "text-amber-300"}>
                  {aiStatus?.configured ? "API Key 已就绪" : "未配置密钥"}
                </span>
              </div>
              <div className="grid grid-cols-3 gap-1.5">
                <div className="col-span-2">
                  <label className="block text-[10px] text-slate-400 mb-1">推理模型</label>
                  <Select
                    value={aiModel}
                    options={(aiStatus?.available_models ?? ["gemini-4-neon"]).map((m) => ({ value: m, label: m }))}
                    onChange={setAiModel}
                    buttonClassName="px-2 py-1 text-[11px] bg-slate-950/90 font-mono-num"
                    ariaLabel="推理模型"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400 mb-1">思考档位</label>
                  <Select
                    value={aiThinking}
                    options={(aiStatus?.available_thinking_levels ?? ["low", "medium", "high", "off"]).map((lv) => ({
                      value: lv,
                      label: lv,
                    }))}
                    onChange={setAiThinking}
                    buttonClassName="px-2 py-1 text-[11px] bg-slate-950/90 font-mono-num"
                    ariaLabel="思考档位"
                  />
                </div>
              </div>
              <p className="text-[10px] text-slate-400 leading-relaxed">
                仅在放量/资金流拐点触发 AI（受冷却期与上限保护），并按时间点严格过滤长桥资讯防未来函数。
              </p>
            </div>
          )}

          {activeStrategy && (
            <div className="grid grid-cols-2 gap-2.5 pt-1">
              {activeStrategy.params.map((spec) => (
                <div key={spec.name}>
                  <label
                    className="block text-[11px] text-slate-400 mb-1 truncate"
                    title={spec.description}
                  >
                    {spec.label}
                  </label>
                  <input
                    type="number"
                    min={spec.min}
                    max={spec.max}
                    step={spec.step}
                    value={params[spec.name] ?? spec.default}
                    onChange={(e) => {
                      const v = spec.type === "int" ? parseInt(e.target.value, 10) : parseFloat(e.target.value);
                      setParams((prev) => ({ ...prev, [spec.name]: Number.isFinite(v) ? v : spec.default }));
                    }}
                    className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
                  />
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Capital & Slippage */}
        <div className="border-t border-slate-800/80 pt-3.5 grid grid-cols-2 gap-2.5">
          <div>
            <label className="block text-[11px] text-slate-400 mb-1">初始资金 (本币)</label>
            <input
              type="number"
              min={1000}
              step={10000}
              value={capital}
              onChange={(e) => setCapital(Math.max(1000, Number(e.target.value) || 100000))}
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
          </div>
          <div>
            <label className="block text-[11px] text-slate-400 mb-1">双边滑点 (bps)</label>
            <input
              type="number"
              min={0}
              max={100}
              step={0.5}
              value={slippageBps}
              onChange={(e) => setSlippageBps(Math.max(0, Number(e.target.value) || 0))}
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
          </div>
        </div>

        {/* Auto-sync Toggle */}
        <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-800/80 bg-slate-900/50 px-3 py-2 cursor-pointer select-none">
          <div>
            <div className="text-[11px] font-medium text-slate-200">缓存缺失时自动拉取</div>
            <div className="text-[10px] text-slate-500">走 HTTP 通道，自动落盘并受配额保护</div>
          </div>
          <input
            type="checkbox"
            checked={autoSync}
            onChange={(e) => setAutoSync(e.target.checked)}
            className="h-4 w-4 accent-cyan-400 rounded cursor-pointer"
          />
        </label>

        {/* Action Buttons */}
        <div className="pt-1 space-y-2">
          <button
            type="button"
            disabled={loading}
            onClick={() => void executeBacktest()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-2.5 text-xs font-semibold text-slate-950 shadow-lg shadow-cyan-500/20 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
          >
            {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-3.5 h-3.5 fill-current" />}
            {loading ? "同步 / 回测计算中..." : "运行单标的回测"}
          </button>

          <button
            type="button"
            disabled={strategyCompareLoading || strategies.length === 0}
            onClick={() => void executeStrategyCompare()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-4 py-2 text-xs font-medium text-amber-200 hover:bg-amber-500/20 disabled:opacity-50 transition cursor-pointer"
          >
            {strategyCompareLoading ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Trophy className="w-3.5 h-3.5 text-amber-400" />
            )}
            {strategyCompareLoading ? "对比多策略中..." : "同股比策略 · 找最优策略"}
          </button>

          <button
            type="button"
            disabled={batchLoading || activeStrategy?.supports_grid === false}
            title={activeStrategy?.supports_grid === false ? "AI 融合策略暂不支持多标的批量扫描" : undefined}
            onClick={() => void executeBatchCompare()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg border border-slate-700/80 bg-slate-900/80 px-4 py-2 text-xs font-medium text-slate-200 hover:bg-slate-800/80 disabled:opacity-50 transition cursor-pointer"
          >
            {batchLoading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Layers className="w-3.5 h-3.5" />}
            {batchLoading
              ? "对比多标的中..."
              : compareSymbols.length > 0
              ? `同策略比自选股 (${compareSymbols.length})`
              : "同策略比股票 · 找最优标的"}
          </button>
        </div>
      </aside>

      {/* Main Research Workspace */}
      <div className="xl:col-span-9 space-y-5 min-w-0">
        {syncNotice && (
          <div className="flex items-start gap-2.5 rounded-xl border border-emerald-500/35 bg-emerald-500/10 px-4 py-3 text-xs text-emerald-200">
            <CloudDownload className="w-4 h-4 text-emerald-400 shrink-0 mt-0.5" />
            <span>
              本地原无缓存，已自动通过 Longbridge HTTP 同步{" "}
              <strong className="font-mono-num">{syncNotice.fetched_bars.toLocaleString()}</strong> 根 K 线（
              <strong className="font-mono-num">{syncNotice.api_calls}</strong> 次 API，
              {syncNotice.new_quota_consumed ? "新占 1 个月度标的配额" : "复用本月配额"}
              ）并写入本地 Parquet 缓存，后续回测零请求。
            </span>
          </div>
        )}

        {result?.ai_stats && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-500/35 bg-indigo-500/10 px-4 py-2.5 text-xs text-indigo-200">
            <div className="inline-flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-indigo-400 shrink-0" />
              <span>
                <strong>{result.ai_stats.provider_label ?? "AI"}</strong> ({result.ai_stats.model}
                {result.ai_stats.thinking_level ? ` · ${result.ai_stats.thinking_level}` : ""}) 共评估{" "}
                <strong className="font-mono-num">{result.ai_stats.calls}</strong> 个量价拐点
                {result.ai_stats.cache_hits > 0 ? `（命中缓存 ${result.ai_stats.cache_hits} 次）` : ""} · 融合{" "}
                <strong className="font-mono-num">{result.ai_stats.news_loaded}</strong> 条无未来函数长桥资讯
              </span>
            </div>
            <div className="flex items-center gap-2 font-mono-num text-[11px]">
              <span className="text-emerald-300">BUY {result.ai_stats.buy_votes}</span>
              <span className="text-rose-300">SELL {result.ai_stats.sell_votes}</span>
              <span className="text-slate-400">HOLD {result.ai_stats.hold_votes}</span>
            </div>
          </div>
        )}

        {error && (
          <div className="flex items-start gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
            <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
            <span>{error}</span>
          </div>
        )}

        {/* KPI Row */}
        {summary && (
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
            <KpiCard
              label="策略总收益"
              value={formatSignedPct(summary.total_return_pct)}
              sublabel={`B&H ${formatSignedPct(summary.buy_hold_return_pct)} · α ${formatSignedPct(summary.alpha_pct)}`}
              tone={summary.total_return_pct >= 0 ? "positive" : "negative"}
              icon={summary.total_return_pct >= 0 ? <ArrowUpRight className="w-3.5 h-3.5 text-emerald-400" /> : <ArrowDownRight className="w-3.5 h-3.5 text-rose-400" />}
            />
            <KpiCard
              label="夏普比率"
              value={summary.sharpe_ratio.toFixed(2)}
              sublabel={`Sortino ${summary.sortino_ratio.toFixed(2)} · Calmar ${summary.calmar_ratio.toFixed(2)}`}
              tone={summary.sharpe_ratio >= 1 ? "positive" : summary.sharpe_ratio < 0 ? "negative" : "accent"}
              icon={<TrendingUp className="w-3.5 h-3.5" />}
            />
            <KpiCard
              label="最大回撤"
              value={`-${summary.max_drawdown_pct.toFixed(2)}%`}
              sublabel={`年化 ${formatSignedPct(summary.annualized_return_pct, 1)}`}
              tone="negative"
              icon={<Activity className="w-3.5 h-3.5" />}
            />
            <KpiCard
              label="胜率 / 盈亏比"
              value={`${summary.win_rate_pct.toFixed(1)}%`}
              sublabel={`PF ${summary.profit_factor.toFixed(2)} · ${summary.closed_round_trips} 回合`}
              tone={summary.win_rate_pct >= 50 ? "positive" : "neutral"}
              icon={<BarChart3 className="w-3.5 h-3.5" />}
            />
            <KpiCard
              label="最终净值"
              value={formatMoney(summary.final_equity, 0)}
              sublabel={`成交 ${summary.total_trades} 笔 · 拒单 ${summary.rejected_orders}`}
              tone={summary.final_equity >= summary.initial_capital ? "positive" : "negative"}
            />
            <KpiCard
              label="摩擦成本"
              value={formatMoney(summary.total_fees + summary.total_slippage)}
              sublabel={`佣${summary.total_commission.toFixed(0)} 税${summary.total_stamp_duty.toFixed(0)} 滑${summary.total_slippage.toFixed(0)}`}
              tone="warning"
              icon={<ShieldAlert className="w-3.5 h-3.5" />}
            />
          </div>
        )}

        {/* TradingView K-Line + Multi-Pane Indicators + Trade Markers */}
        {result ? (
          <>
            <KlineChart
              symbol={result.summary.symbol}
              symbolName={getSymbolName(result.summary.symbol)}
              period={result.summary.period}
              timezone={result.summary.timezone}
              bars={result.bars ?? EMPTY_BARS}
              fills={result.fills}
              indicators={result.indicators}
              focusTime={focusTime}
              height={500}
            />

            {/* Equity + Underwater Drawdown & PnL Distribution */}
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
              <div className="lg:col-span-7">
                <EquityDrawdownChart
                  equityCurve={result.equity_curve}
                  initialCapital={result.summary.initial_capital}
                  height={320}
                />
              </div>
              <div className="lg:col-span-5">
                <PnlDistributionChart
                  roundTrips={result.round_trips}
                  dailyReturns={result.daily_returns}
                  height={320}
                />
              </div>
            </div>
          </>
        ) : (
          <div className="rounded-xl border border-dashed border-slate-800 bg-[#0d1424]/60 p-14 text-center space-y-2">
            <p className="text-sm font-medium text-slate-200">
              {loading ? "正在加载本地 Parquet 数据并执行回测..." : "选择左侧标的与策略参数，点击「运行单标的回测」或下方横向择优开始研究"}
            </p>
            <p className="text-xs text-slate-500">
              已开启「缓存缺失时自动拉取」：若本地尚无该标的缓存，点击运行将自动通过 Longbridge 同步并出图（如未授权将自动弹窗引导连接）。
            </p>
          </div>
        )}

        {/* Interactive Trade Ledger & Dual-Axis Comparison Arena (Strategy Arena + Multi-Symbol Screening) */}
        <div
          ref={comparisonPanelRef}
          className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden"
        >
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <div className="flex flex-wrap items-center gap-1.5">
              {result && (
                <>
                  <button
                    type="button"
                    onClick={() => setTableTab("roundtrips")}
                    className={`px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                      tableTab === "roundtrips"
                        ? "bg-slate-800 text-cyan-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    完整回合 ({result.round_trips.length})
                  </button>
                  <button
                    type="button"
                    onClick={() => setTableTab("fills")}
                    className={`px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                      tableTab === "fills"
                        ? "bg-slate-800 text-cyan-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    成交流水 ({result.fills.length})
                  </button>
                  <button
                    type="button"
                    onClick={() => setTableTab("news")}
                    className={`inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                      tableTab === "news"
                        ? "bg-slate-800 text-cyan-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    <Newspaper className="w-3.5 h-3.5" />
                    长桥资讯{newsLoadedFor === result.summary.symbol ? ` (${symbolNews.length})` : ""}
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={() => setTableTab("strategy_compare")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                  tableTab === "strategy_compare"
                    ? "bg-slate-800 text-amber-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Trophy className="w-3.5 h-3.5" />
                策略横评 · 选最优策略
                {strategyCompareResult ? ` (${strategyCompareResult.results.length})` : ""}
              </button>
              <button
                type="button"
                onClick={() => setTableTab("batch")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                  tableTab === "batch"
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Layers className="w-3.5 h-3.5" />
                标的横评 · 选最优股票
                {batchResult ? ` (${batchResult.results.length})` : ""}
              </button>
            </div>

            {tableTab === "fills" && result && (
              <div className="flex items-center gap-1">
                {(["ALL", "BUY", "SELL"] as const).map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => setSideFilter(s)}
                    className={`px-2 py-1 rounded text-[11px] font-medium transition cursor-pointer ${
                      sideFilter === s
                        ? "bg-cyan-500/20 text-cyan-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {s}
                  </button>
                ))}
              </div>
            )}

            {(tableTab === "strategy_compare" || tableTab === "batch") && (
              <div className="flex items-center gap-2">
                <span className="text-[11px] text-slate-400">排序指标</span>
                <Select
                  value={compareMetric}
                  options={COMPARE_METRIC_OPTIONS}
                  onChange={setCompareMetric}
                  buttonClassName="px-2.5 py-1 text-[11px]"
                  align="right"
                  ariaLabel="排序指标"
                />
              </div>
            )}

            {result && (tableTab === "roundtrips" || tableTab === "fills") && (
              <span className="text-[11px] text-slate-500">
                点击任意行可将上方 K 线图瞬间定位至该成交位置
              </span>
            )}
          </div>

          <div className="overflow-x-auto max-h-[520px]">
            {tableTab === "roundtrips" && result && (
              <table className="w-full text-left text-xs">
                <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-4 py-2.5">#</th>
                    <th className="px-4 py-2.5">入场时间</th>
                    <th className="px-4 py-2.5">出场时间</th>
                    <th className="px-4 py-2.5 text-right">股数</th>
                    <th className="px-4 py-2.5 text-right">入场价 → 出场价</th>
                    <th className="px-4 py-2.5 text-right">持仓时长</th>
                    <th className="px-4 py-2.5 text-right">净盈亏</th>
                    <th className="px-4 py-2.5 text-right">收益率</th>
                    <th className="px-4 py-2.5 text-right">费用</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono-num">
                  {result.round_trips.length === 0 ? (
                    <tr>
                      <td colSpan={9} className="px-4 py-8 text-center text-slate-500 font-sans">
                        当前参数与区间内暂无已平仓回合
                      </td>
                    </tr>
                  ) : (
                    result.round_trips.map((rt, idx) => {
                      const rowKey = `rt-${idx}`;
                      const isSelected = selectedRowKey === rowKey;
                      return (
                        <tr
                          key={rowKey}
                          onClick={() => {
                            setSelectedRowKey(rowKey);
                            setFocusTime(rt.entry_time);
                          }}
                          className={`cursor-pointer transition ${
                            isSelected ? "bg-cyan-500/12" : "hover:bg-slate-800/45"
                          }`}
                        >
                          <td className="px-4 py-2.5 text-slate-500">#{idx + 1}</td>
                          <td className="px-4 py-2.5 text-slate-300">{formatIsoShort(rt.entry_ts, result.summary.timezone)}</td>
                          <td className="px-4 py-2.5 text-slate-300">{formatIsoShort(rt.exit_ts, result.summary.timezone)}</td>
                          <td className="px-4 py-2.5 text-right text-slate-200">{rt.quantity.toLocaleString()}</td>
                          <td className="px-4 py-2.5 text-right text-slate-200">
                            {rt.entry_price.toFixed(3)} → {rt.exit_price.toFixed(3)}
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-400">
                            {rt.holding_minutes >= 60
                              ? `${(rt.holding_minutes / 60).toFixed(1)}h`
                              : `${rt.holding_minutes.toFixed(0)}m`}
                          </td>
                          <td className={`px-4 py-2.5 text-right font-semibold ${rt.pnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                            {rt.pnl >= 0 ? "+" : ""}
                            {formatMoney(rt.pnl)}
                          </td>
                          <td className={`px-4 py-2.5 text-right ${rt.return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                            {formatSignedPct(rt.return_pct)}
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-400">{rt.fees.toFixed(2)}</td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            )}

            {tableTab === "fills" && result && (
              <table className="w-full text-left text-xs">
                <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-4 py-2.5">成交时间</th>
                    <th className="px-4 py-2.5">方向</th>
                    <th className="px-4 py-2.5 text-right">股数</th>
                    <th className="px-4 py-2.5 text-right">成交价</th>
                    <th className="px-4 py-2.5 text-right">佣金 + 印花税</th>
                    <th className="px-4 py-2.5">信号原因</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono-num">
                  {filteredFills.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="px-4 py-8 text-center text-slate-500 font-sans">
                        无匹配成交记录
                      </td>
                    </tr>
                  ) : (
                    filteredFills.map((f) => {
                      const isSelected = selectedRowKey === f.fill_id;
                      return (
                        <tr
                          key={f.fill_id}
                          onClick={() => {
                            setSelectedRowKey(f.fill_id);
                            setFocusTime(f.time);
                          }}
                          className={`cursor-pointer transition ${
                            isSelected ? "bg-cyan-500/12" : "hover:bg-slate-800/45"
                          }`}
                        >
                          <td className="px-4 py-2.5 text-slate-300">{formatIsoShort(f.timestamp, result.summary.timezone)}</td>
                          <td className="px-4 py-2.5">
                            <span
                              className={`inline-flex px-2 py-0.5 rounded text-[10px] font-semibold ${
                                f.side === "BUY"
                                  ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                                  : "bg-rose-500/15 text-rose-300 border border-rose-500/30"
                              }`}
                            >
                              {f.side}
                            </span>
                          </td>
                          <td className="px-4 py-2.5 text-right text-slate-200">{f.quantity.toLocaleString()}</td>
                          <td className="px-4 py-2.5 text-right text-slate-100">{f.price.toFixed(4)}</td>
                          <td className="px-4 py-2.5 text-right text-slate-400">
                            {f.commission.toFixed(2)} / {f.stamp_duty.toFixed(2)}
                          </td>
                          <td className="px-4 py-2.5 text-slate-300 font-sans">{f.reason}</td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            )}

            {tableTab === "news" && result && (
              <div className="divide-y divide-slate-800/60">
                {newsLoading ? (
                  <div className="py-10 flex items-center justify-center gap-2 text-xs text-slate-400">
                    <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                    正在拉取 {result.summary.symbol} 长桥实时资讯...
                  </div>
                ) : newsError ? (
                  <div className="p-4 text-xs text-rose-300">{newsError}</div>
                ) : symbolNews.length === 0 ? (
                  <div className="py-10 text-center text-xs text-slate-500">
                    暂无 {result.summary.symbol} 相关长桥资讯
                  </div>
                ) : (
                  symbolNews.map((item) => {
                    const href = safeExternalUrl(item.url);
                    const cleanTitle = cleanLongbridgeText(item.title);
                    const cleanDesc = cleanLongbridgeText(item.description);
                    const headline = cleanTitle || cleanDesc || `${result.summary.symbol} 长桥资讯`;
                    const bodyText = cleanTitle ? cleanDesc : "";
                    const inner = (
                      <>
                        <div className="flex items-start justify-between gap-3">
                          <span className="text-xs font-medium text-slate-100 group-hover:text-cyan-300 group-hover:underline underline-offset-2 inline-flex items-center gap-1.5 min-w-0">
                            <span>{headline}</span>
                            {href && (
                              <ExternalLink className="w-3 h-3 text-slate-400 group-hover:text-cyan-300 shrink-0 transition" />
                            )}
                          </span>
                          <span className="text-[11px] font-mono-num text-slate-500 whitespace-nowrap shrink-0">
                            {formatIsoShort(item.published_at, result.summary.timezone)}
                          </span>
                        </div>
                        {bodyText && (
                          <p className="text-[11px] text-slate-400 line-clamp-2">{bodyText}</p>
                        )}
                      </>
                    );
                    return href ? (
                      <a
                        key={item.id}
                        href={href}
                        target="_blank"
                        rel="noopener noreferrer"
                        title={href}
                        className="group block px-4 py-3 hover:bg-slate-800/45 transition space-y-1 cursor-pointer no-underline"
                      >
                        {inner}
                      </a>
                    ) : (
                      <div key={item.id} className="px-4 py-3 space-y-1">
                        {inner}
                      </div>
                    );
                  })
                )}
              </div>
            )}

            {tableTab === "strategy_compare" && (
              <div className="space-y-3 p-4">
                {/* Strategy Multi-Select Toolbar */}
                <div className="rounded-xl border border-slate-800/80 bg-slate-900/50 p-3 space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs text-slate-300">
                      目标标的：<strong className="font-mono-num text-cyan-300">{symbol}</strong>
                      {currentSymbolName && <span className="ml-1 text-slate-400">{currentSymbolName}</span>}
                      <span className="ml-2 text-[11px] text-slate-500 font-mono-num">
                        {period} · 已选 {selectedCompareStrategies.length}/{strategies.length} 个策略
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 text-[11px]">
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedCompareStrategies(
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
                          setSelectedCompareStrategies(
                            strategies.filter((s) => s.category === "volume_price").map((s) => s.type)
                          )
                        }
                        className="text-emerald-400 hover:text-emerald-300 cursor-pointer"
                      >
                        仅量价
                      </button>
                      <span className="text-slate-700">·</span>
                      <button
                        type="button"
                        onClick={() => setSelectedCompareStrategies(strategies.map((s) => s.type))}
                        className="inline-flex items-center gap-0.5 text-indigo-300 hover:text-indigo-200 cursor-pointer"
                      >
                        <Sparkles className="w-3 h-3" />
                        全选(含 AI)
                      </button>
                      <button
                        type="button"
                        disabled={strategyCompareLoading || selectedCompareStrategies.length === 0}
                        onClick={() => void executeStrategyCompare()}
                        className="ml-1 inline-flex items-center gap-1.5 rounded-lg bg-amber-500/20 border border-amber-400/40 px-3 py-1 text-xs font-semibold text-amber-200 hover:bg-amber-500/30 disabled:opacity-50 transition cursor-pointer"
                      >
                        {strategyCompareLoading ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Trophy className="w-3.5 h-3.5" />
                        )}
                        {strategyCompareLoading ? "对比计算中..." : "开始策略横评"}
                      </button>
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    {strategies.map((s) => {
                      const picked = selectedCompareStrategies.includes(s.type);
                      const isAi = s.category === "ai";
                      return (
                        <button
                          key={s.type}
                          type="button"
                          onClick={() => toggleCompareStrategy(s.type)}
                          className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] border transition cursor-pointer ${
                            picked
                              ? isAi
                                ? "bg-indigo-500/20 text-indigo-200 border-indigo-400/45"
                                : "bg-cyan-500/15 text-cyan-200 border-cyan-500/40"
                              : "bg-slate-950/60 text-slate-400 border-slate-800 hover:text-slate-200 hover:border-slate-700"
                          }`}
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
                      );
                    })}
                  </div>
                </div>

                {/* Winner Banner */}
                {rankedStrategyRows.length > 0 && strategyCompareResult && (() => {
                  const best = rankedStrategyRows[0];
                  return (
                    <div className="rounded-xl border border-amber-500/35 bg-gradient-to-r from-amber-500/12 via-[#0d1424] to-emerald-500/10 px-4 py-3 flex flex-wrap items-center justify-between gap-3">
                      <div className="space-y-1 min-w-0">
                        <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-300">
                          <Trophy className="w-3.5 h-3.5" />
                          {strategyCompareResult.symbol} 最优策略（按{compareMetricLabel} · {strategyCompareResult.bars_count.toLocaleString()} 根 {strategyCompareResult.period} K 线）
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="inline-flex items-center gap-1.5 text-sm font-bold text-slate-100">
                            {best.category === "ai" && <Sparkles className="w-3.5 h-3.5 text-indigo-300" />}
                            {best.display_name}
                          </span>
                          <span className="px-2 py-0.5 rounded-full bg-amber-500/15 border border-amber-400/35 text-[11px] font-mono-num text-amber-200">
                            {formatMetricBadge(best, compareMetric)}
                          </span>
                          <span className="text-[11px] font-mono-num text-slate-400">
                            收益{" "}
                            <strong className={best.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}>
                              {formatSignedPct(best.total_return_pct)}
                            </strong>{" "}
                            · α{" "}
                            <strong className={best.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"}>
                              {formatSignedPct(best.alpha_pct)}
                            </strong>{" "}
                            · 回撤 <strong className="text-rose-400">-{best.max_drawdown_pct.toFixed(2)}%</strong> · 胜率{" "}
                            <strong className="text-slate-200">{best.win_rate_pct.toFixed(1)}%</strong>
                          </span>
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setStrategyType(best.strategy_type);
                          setParams(best.params);
                          void executeBacktest({
                            symbol: strategyCompareResult.symbol,
                            period: strategyCompareResult.period,
                            strategyType: best.strategy_type,
                            params: best.params,
                          });
                        }}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-amber-500/20 border border-amber-400/45 px-3 py-1.5 text-xs font-semibold text-amber-100 hover:bg-amber-500/30 shrink-0 transition cursor-pointer"
                      >
                        载入最优策略并出图
                        <ArrowUpRight className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  );
                })()}

                {/* Ranked Strategy Table */}
                {strategyCompareLoading && rankedStrategyRows.length === 0 ? (
                  <div className="py-10 flex items-center justify-center gap-2 text-xs text-slate-400">
                    <Loader2 className="w-4 h-4 animate-spin text-amber-400" />
                    正在使用同一份 K 线横向评估 {selectedCompareStrategies.length} 个策略...
                  </div>
                ) : rankedStrategyRows.length === 0 ? (
                  <div className="py-8 text-center text-xs text-slate-500">
                    勾选待对比的策略，点击「开始策略横评」即可查出 <strong className="text-slate-300">{symbol}</strong> 在哪套策略下表现最好
                  </div>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                      <tr>
                        <th className="px-3 py-2.5">#</th>
                        <th className="px-3 py-2.5">策略名称</th>
                        <th className="px-3 py-2.5 text-right">策略收益</th>
                        <th className="px-3 py-2.5 text-right">超额 α</th>
                        <th className="px-3 py-2.5 text-right">夏普</th>
                        <th className="px-3 py-2.5 text-right">卡玛</th>
                        <th className="px-3 py-2.5 text-right">最大回撤</th>
                        <th className="px-3 py-2.5 text-right">胜率 (回合)</th>
                        <th className="px-3 py-2.5 text-right">摩擦成本</th>
                        <th className="px-3 py-2.5 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60 font-mono-num">
                      {rankedStrategyRows.map((row, idx) => (
                        <tr
                          key={row.strategy_type}
                          className={
                            idx === 0
                              ? "bg-amber-500/8 hover:bg-amber-500/12"
                              : "hover:bg-slate-800/45"
                          }
                        >
                          <td className="px-3 py-2.5">
                            <span
                              className={`inline-flex items-center justify-center min-w-[22px] px-1.5 py-0.5 rounded text-[10px] font-bold ${
                                idx === 0
                                  ? "bg-amber-500/25 text-amber-200 border border-amber-400/40"
                                  : "text-slate-400"
                              }`}
                            >
                              #{idx + 1}
                            </span>
                          </td>
                          <td className="px-3 py-2.5 font-sans">
                            <div className="flex items-center gap-1.5">
                              {row.category === "ai" && (
                                <Sparkles className="w-3.5 h-3.5 text-indigo-300 shrink-0" />
                              )}
                              <span className="font-semibold text-slate-100">{row.display_name}</span>
                              <span
                                className={`px-1.5 py-0.5 rounded text-[10px] border ${
                                  row.category === "volume_price"
                                    ? "bg-emerald-500/12 text-emerald-300 border-emerald-500/25"
                                    : row.category === "ai"
                                    ? "bg-indigo-500/15 text-indigo-300 border-indigo-500/30"
                                    : "bg-slate-800 text-slate-400 border-slate-700"
                                }`}
                              >
                                {row.category === "volume_price"
                                  ? "量价"
                                  : row.category === "ai"
                                  ? "AI"
                                  : "经典"}
                              </span>
                            </div>
                          </td>
                          <td
                            className={`px-3 py-2.5 text-right font-semibold ${
                              row.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                            }`}
                          >
                            {formatSignedPct(row.total_return_pct)}
                          </td>
                          <td
                            className={`px-3 py-2.5 text-right ${
                              row.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"
                            }`}
                          >
                            {formatSignedPct(row.alpha_pct)}
                          </td>
                          <td className="px-3 py-2.5 text-right text-cyan-300 font-semibold">
                            {row.sharpe_ratio.toFixed(2)}
                          </td>
                          <td className="px-3 py-2.5 text-right text-slate-300">
                            {row.calmar_ratio.toFixed(2)}
                          </td>
                          <td className="px-3 py-2.5 text-right text-rose-400">
                            -{row.max_drawdown_pct.toFixed(2)}%
                          </td>
                          <td className="px-3 py-2.5 text-right text-slate-300">
                            {row.win_rate_pct.toFixed(1)}% ({row.closed_round_trips})
                          </td>
                          <td className="px-3 py-2.5 text-right text-slate-400">
                            {formatMoney(row.total_fees + row.total_slippage, 0)}
                          </td>
                          <td className="px-3 py-2.5 text-right font-sans">
                            <button
                              type="button"
                              onClick={() => {
                                setStrategyType(row.strategy_type);
                                setParams(row.params);
                                void executeBacktest({
                                  symbol: strategyCompareResult?.symbol ?? symbol,
                                  period: strategyCompareResult?.period ?? period,
                                  strategyType: row.strategy_type,
                                  params: row.params,
                                });
                              }}
                              className="text-cyan-400 hover:text-cyan-300 text-xs font-medium cursor-pointer"
                            >
                              查看 K 线 →
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}

                {strategyCompareResult && strategyCompareResult.skipped.length > 0 && (
                  <div className="rounded-lg border border-amber-500/25 bg-amber-500/8 px-3 py-2 text-[11px] text-amber-200/90">
                    已跳过策略：
                    {strategyCompareResult.skipped
                      .map((s) => `${s.strategy_type}（${s.reason}）`)
                      .join("；")}
                  </div>
                )}
              </div>
            )}

            {tableTab === "batch" && (
              <div className="space-y-3 p-4">
                {/* Multi-Symbol Selector Toolbar */}
                <div className="rounded-xl border border-slate-800/80 bg-slate-900/50 p-3 space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs text-slate-300">
                      当前策略：
                      <strong className="text-cyan-300">
                        {activeStrategy?.display_name ?? strategyType}
                      </strong>
                      <span className="ml-2 text-[11px] text-slate-500 font-mono-num">
                        {period} · 已选 {compareSymbols.length} 只标的
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 text-[11px]">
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
                        同周期已缓存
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
                        全部观察池
                      </button>
                      <span className="text-slate-700">·</span>
                      <button
                        type="button"
                        onClick={() => {
                          const cur = symbol.trim().toUpperCase();
                          if (cur && !compareSymbols.includes(cur)) {
                            setCompareSymbols([...compareSymbols, cur]);
                          }
                        }}
                        className="text-emerald-400 hover:text-emerald-300 cursor-pointer"
                      >
                        + 当前标的
                      </button>
                      {compareSymbols.length > 0 && (
                        <>
                          <span className="text-slate-700">·</span>
                          <button
                            type="button"
                            onClick={() => setCompareSymbols([])}
                            className="text-slate-500 hover:text-slate-300 cursor-pointer"
                          >
                            清空
                          </button>
                        </>
                      )}
                      <button
                        type="button"
                        disabled={batchLoading || activeStrategy?.supports_grid === false}
                        onClick={() => void executeBatchCompare()}
                        className="ml-1 inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-400/40 px-3 py-1 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50 transition cursor-pointer"
                      >
                        {batchLoading ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Layers className="w-3.5 h-3.5" />
                        )}
                        {batchLoading ? "横向对比中..." : "开始标的横评"}
                      </button>
                    </div>
                  </div>

                  <SymbolMultiInput
                    symbols={compareSymbols}
                    symbolNames={symbolNames}
                    onChange={setCompareSymbols}
                    onResolveName={onResolveSymbolName}
                    onCatalogSynced={onDataChanged}
                    placeholder="搜索并添加多只标的对比（如 苹果 / 英伟达 / 腾讯 / 贵州茅台；留空默认对比同周期已缓存标的）"
                  />
                </div>

                {/* Winner Banner */}
                {rankedBatchRows.length > 0 && batchResult && (() => {
                  const best = rankedBatchRows[0];
                  const bestName = getSymbolName(best.symbol);
                  const stratMeta = strategies.find((s) => s.type === batchResult.strategy_type);
                  return (
                    <div className="rounded-xl border border-emerald-500/35 bg-gradient-to-r from-emerald-500/12 via-[#0d1424] to-cyan-500/10 px-4 py-3 flex flex-wrap items-center justify-between gap-3">
                      <div className="space-y-1 min-w-0">
                        <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-emerald-300">
                          <Trophy className="w-3.5 h-3.5" />
                          {stratMeta?.display_name ?? batchResult.strategy_type} 最优标的（按{compareMetricLabel} · 共 {rankedBatchRows.length} 只标的）
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-bold font-mono-num text-slate-100">
                            {best.symbol}
                            {bestName && (
                              <span className="ml-1.5 font-sans font-medium text-slate-300">
                                {bestName}
                              </span>
                            )}
                          </span>
                          <span className="px-2 py-0.5 rounded-full bg-emerald-500/15 border border-emerald-400/35 text-[11px] font-mono-num text-emerald-200">
                            {formatMetricBadge(best, compareMetric)}
                          </span>
                          <span className="text-[11px] font-mono-num text-slate-400">
                            收益{" "}
                            <strong className={best.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}>
                              {formatSignedPct(best.total_return_pct)}
                            </strong>{" "}
                            · α{" "}
                            <strong className={best.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"}>
                              {formatSignedPct(best.alpha_pct)}
                            </strong>{" "}
                            · 回撤 <strong className="text-rose-400">-{best.max_drawdown_pct.toFixed(2)}%</strong> · 胜率{" "}
                            <strong className="text-slate-200">{best.win_rate_pct.toFixed(1)}%</strong>
                          </span>
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setSymbol(best.symbol);
                          setPeriod(best.period);
                          void executeBacktest({
                            symbol: best.symbol,
                            period: best.period,
                            strategyType: batchResult.strategy_type,
                            params: batchResult.params,
                          });
                        }}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500/20 border border-emerald-400/45 px-3 py-1.5 text-xs font-semibold text-emerald-100 hover:bg-emerald-500/30 shrink-0 transition cursor-pointer"
                      >
                        查看最优标的 K 线
                        <ArrowUpRight className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  );
                })()}

                {/* Ranked Symbol Table */}
                {batchLoading && rankedBatchRows.length === 0 ? (
                  <div className="py-10 flex items-center justify-center gap-2 text-xs text-slate-400">
                    <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                    正在用「{activeStrategy?.display_name ?? strategyType}」批量回测选中标的...
                  </div>
                ) : rankedBatchRows.length === 0 ? (
                  <div className="py-8 text-center text-xs text-slate-500">
                    在上方选择多只标的（或留空默认扫描同周期已缓存标的），点击「开始标的横评」找出该策略表现最好的股票
                  </div>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                      <tr>
                        <th className="px-3 py-2.5">#</th>
                        <th className="px-3 py-2.5">标的</th>
                        <th className="px-3 py-2.5">市场</th>
                        <th className="px-3 py-2.5 text-right">K 线数</th>
                        <th className="px-3 py-2.5 text-right">策略收益</th>
                        <th className="px-3 py-2.5 text-right">买入持有</th>
                        <th className="px-3 py-2.5 text-right">超额 α</th>
                        <th className="px-3 py-2.5 text-right">夏普</th>
                        <th className="px-3 py-2.5 text-right">最大回撤</th>
                        <th className="px-3 py-2.5 text-right">胜率 (回合)</th>
                        <th className="px-3 py-2.5 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60 font-mono-num">
                      {rankedBatchRows.map((r, idx) => {
                        const rName = getSymbolName(r.symbol);
                        return (
                          <tr
                            key={r.symbol}
                            className={
                              idx === 0
                                ? "bg-emerald-500/8 hover:bg-emerald-500/12"
                                : "hover:bg-slate-800/45"
                            }
                          >
                            <td className="px-3 py-2.5">
                              <span
                                className={`inline-flex items-center justify-center min-w-[22px] px-1.5 py-0.5 rounded text-[10px] font-bold ${
                                  idx === 0
                                    ? "bg-emerald-500/25 text-emerald-200 border border-emerald-400/40"
                                    : "text-slate-400"
                                }`}
                              >
                                #{idx + 1}
                              </span>
                            </td>
                            <td className="px-3 py-2.5">
                              <div className="font-semibold text-slate-100">{r.symbol}</div>
                              {rName && <div className="text-[11px] text-slate-500 font-sans">{rName}</div>}
                            </td>
                            <td className="px-3 py-2.5">
                              <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(r.market)}`}>
                                {r.market}
                              </span>
                            </td>
                            <td className="px-3 py-2.5 text-right text-slate-400">{r.bars_count.toLocaleString()}</td>
                            <td className={`px-3 py-2.5 text-right font-semibold ${r.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                              {formatSignedPct(r.total_return_pct)}
                            </td>
                            <td className="px-3 py-2.5 text-right text-slate-300">{formatSignedPct(r.buy_hold_return_pct)}</td>
                            <td className={`px-3 py-2.5 text-right ${r.alpha_pct >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                              {formatSignedPct(r.alpha_pct)}
                            </td>
                            <td className="px-3 py-2.5 text-right text-cyan-300 font-semibold">{r.sharpe_ratio.toFixed(2)}</td>
                            <td className="px-3 py-2.5 text-right text-rose-400">-{r.max_drawdown_pct.toFixed(2)}%</td>
                            <td className="px-3 py-2.5 text-right text-slate-300">
                              {r.win_rate_pct.toFixed(1)}% ({r.closed_round_trips})
                            </td>
                            <td className="px-3 py-2.5 text-right font-sans">
                              <button
                                type="button"
                                onClick={() => {
                                  setSymbol(r.symbol);
                                  setPeriod(r.period);
                                  void executeBacktest({
                                    symbol: r.symbol,
                                    period: r.period,
                                    strategyType: batchResult?.strategy_type ?? strategyType,
                                    params: batchResult?.params ?? params,
                                  });
                                }}
                                className="text-cyan-400 hover:text-cyan-300 text-xs font-medium cursor-pointer"
                              >
                                查看 K 线 →
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}

                {batchResult && batchResult.missing_symbols.length > 0 && (
                  <div className="rounded-lg border border-amber-500/25 bg-amber-500/8 px-3 py-2 text-[11px] text-amber-200/90">
                    以下标的暂无可用 K 线或跳过：{batchResult.missing_symbols.join("、")}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function SlidersIcon() {
  return (
    <span className="inline-flex h-6 w-6 items-center justify-center rounded-md bg-cyan-500/15 text-cyan-400">
      <Activity className="w-3.5 h-3.5" />
    </span>
  );
}
