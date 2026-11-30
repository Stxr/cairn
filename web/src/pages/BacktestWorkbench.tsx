import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  ArrowDownRight,
  ArrowUpRight,
  BarChart3,
  ExternalLink,
  LineChart,
  Loader2,
  Newspaper,
  Play,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  TrendingUp,
  Trophy,
} from "lucide-react";
import { EquityDrawdownChart } from "../components/charts/EquityDrawdownChart";
import { KlineChart } from "../components/charts/KlineChart";
import { PnlDistributionChart } from "../components/charts/PnlDistributionChart";
import { HelpPopover } from "../components/ui/HelpPopover";
import { KpiCard } from "../components/ui/KpiCard";
import { NumberInput } from "../components/ui/NumberInput";
import { Select, type SelectOption } from "../components/ui/Select";
import { StrategyParamsFields } from "../components/ui/StrategyParamsFields";
import { SymbolInput } from "../components/ui/SymbolInput";
import {
  CustomDateRangeRow,
  TimeWindowSelect,
  resolveTimeWindowQuery,
} from "../components/ui/TimeWindowControls";
import { toast } from "../components/ui/Toast";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  formatMoney,
  formatSignedPct,
  safeExternalUrl,
} from "../lib/api";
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
import { KPI_GLOSSARY, getStrategyHelp } from "../lib/glossary";
import {
  type QueryRecord,
  getInitialTabParams,
  readEnumParam,
  readNumberParam,
  readPrefixedNumberParams,
  useTabQuerySync,
} from "../lib/router";
import type {
  AdjustMode,
  AiStatus,
  BacktestRunResponse,
  BarPoint,
  CacheItem,
  NewsContentItem,
  Period,
  StrategyMeta,
  TradeSessionFilter,
  UniverseSymbolItem,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];

interface BacktestWorkbenchProps {
  active?: boolean;
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  strategies: StrategyMeta[];
  aiStatus?: AiStatus | null;
  onOpenCompare?: () => void;
  onOpenResearch?: (preset: { symbol: string; period?: Period }) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

const VALID_TABLE_TABS = ["roundtrips", "fills", "news"] as const;
const DAYS_PRESET_OPTIONS: SelectOption<string>[] = buildBacktestDaysOptions("全部本地缓存");

const WORKBENCH_COMMON_DEFAULTS: BacktestCommonPrefs = {
  ...DEFAULT_BACKTEST_COMMON_PREFS,
};

export function BacktestWorkbench({
  active = true,
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  aiStatus,
  onOpenCompare,
  onOpenResearch,
  onResolveSymbolName,
  onDataChanged,
}: BacktestWorkbenchProps) {
  const initialQuery = useMemo(() => getInitialTabParams("backtest"), []);
  const initialUrlSymbol = initialQuery.get("symbol")?.trim().toUpperCase() || "";
  const initialUrlStrategy = initialQuery.get("strategy")?.trim() || "";
  const initialUrlParams = useMemo(() => readPrefixedNumberParams(initialQuery), [initialQuery]);
  const initialUrlFocus = useMemo(() => {
    const f = readNumberParam(initialQuery, "focus", Number.NaN);
    return Number.isFinite(f) && f > 0 ? f : undefined;
  }, [initialQuery]);
  const hasInitialUrlIntent = Boolean(
    initialUrlSymbol ||
      initialUrlStrategy ||
      initialUrlParams ||
      initialQuery.has("period") ||
      initialQuery.has("days")
  );

  // Hydrate shared backtest prefs from URL query on first mount if explicit URL params were provided
  const initialPrefPatchRef = useRef(false);
  if (!initialPrefPatchRef.current) {
    initialPrefPatchRef.current = true;
    const patch = extractBacktestPrefsFromQuery(initialQuery);
    if (Object.keys(patch).length > 0) {
      updateBacktestCommonPrefs(patch);
    }
  }

  const [symbol, setSymbol] = useState<string>(
    () => initialUrlSymbol || cacheItems[0]?.symbol || universeSymbols[0]?.symbol || "700.HK"
  );
  const { prefs, setPref, updatePrefs } = useBacktestCommonPrefs(WORKBENCH_COMMON_DEFAULTS);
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
  const [strategyType, setStrategyType] = useState<string>(
    () => initialUrlStrategy || strategies[0]?.type || "vwap_reversion"
  );
  const [params, setParams] = useState<Record<string, number>>(() =>
    buildDefaultStrategyParams(
      strategies,
      initialUrlStrategy || strategies[0]?.type || "vwap_reversion",
      initialUrlParams
    )
  );
  const [aiModel, setAiModel] = useState<string>(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState<string>(aiStatus?.thinking_level ?? "medium");

  const hasAutoRunRef = useRef<boolean>(false);
  const runSeqRef = useRef<number>(0);

  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<BacktestRunResponse | null>(null);
  const [tableTab, setTableTab] = useState<"roundtrips" | "fills" | "news">(() =>
    readEnumParam(initialQuery, "tab", VALID_TABLE_TABS, "roundtrips")
  );
  const [sideFilter, setSideFilter] = useState<"ALL" | "BUY" | "SELL">("ALL");
  const [focusTime, setFocusTime] = useState<number | null>(() => initialUrlFocus ?? null);
  const [selectedRowKey, setSelectedRowKey] = useState<string | null>(null);

  const [symbolNews, setSymbolNews] = useState<NewsContentItem[]>([]);
  const [newsLoadedFor, setNewsLoadedFor] = useState<string>("");
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsError, setNewsError] = useState<string | null>(null);

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  const strategyGroups = useMemo(() => {
    return {
      macro: strategies.filter((s) => s.category === "macro"),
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
      const res = await api.getNews({
        symbol: sym,
        limit: 20,
        include_topics: false,
        include_temps: false,
      });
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

  const [syncingLatest, setSyncingLatest] = useState(false);

  const executeBacktest = async (override?: {
    symbol?: string;
    period?: Period;
    strategyType?: string;
    params?: Record<string, number>;
    focusTime?: number;
    daysPreset?: string;
    startDate?: string;
    endDate?: string;
    adjust?: AdjustMode;
    session?: TradeSessionFilter;
    capital?: number;
    positionPct?: number;
    cashYield?: number;
    slippageBps?: number;
    refreshLatest?: boolean;
    manualRefresh?: boolean;
  }) => {
    const sym = (override?.symbol ?? symbol).trim().toUpperCase();
    const per = override?.period ?? period;
    const stType = override?.strategyType ?? strategyType;
    const stParams = override?.params ?? params;
    const effDaysPreset = override?.daysPreset ?? daysPreset;
    const effStart = override?.startDate ?? startDate;
    const effEnd = override?.endDate ?? endDate;
    const effAdjust = override?.adjust ?? adjust;
    const effSession = override?.session ?? session;
    const effCapital = override?.capital ?? capital;
    const effPositionPct = override?.positionPct ?? positionPct;
    const effCashYield = override?.cashYield ?? cashYield;
    const effSlippage = override?.slippageBps ?? slippageBps;

    if (!sym) return;
    const windowQuery = resolveTimeWindowQuery(effDaysPreset, effStart, effEnd);
    if (!windowQuery.valid) {
      toast.warning("自定义区间请先选择起始日期");
      return;
    }
    const seq = ++runSeqRef.current;
    setLoading(true);
    if (override?.refreshLatest) setSyncingLatest(true);
    try {
      const data = await api.runBacktest({
        symbol: sym,
        period: per,
        strategy_type: stType,
        params: stParams,
        start: windowQuery.start,
        end: windowQuery.end,
        days: windowQuery.days,
        capital: effCapital,
        position_pct: effPositionPct,
        slippage_bps: effSlippage,
        cash_yield_annual: effCashYield,
        adjust: effAdjust,
        session: effSession,
        auto_sync: autoSync,
        refresh_latest: Boolean(override?.refreshLatest),
        ai_model: stType === "ai_fusion" && aiModel ? aiModel : null,
        ai_thinking_level: stType === "ai_fusion" && aiThinking ? aiThinking : null,
      });
      if (runSeqRef.current !== seq) return;
      setResult(data);
      if (data.sync_info?.synced && data.sync_info.fetched_bars > 0) {
        toast.success(`已同步最新 ${data.sync_info.fetched_bars.toLocaleString()} 根 K 线`, {
          description: `${data.sync_info.api_calls} 次 API · ${
            data.sync_info.new_quota_consumed ? "新占 1 个月度标的配额" : "复用本月配额"
          }，已写入本地缓存`,
          duration: 5000,
        });
        onDataChanged?.();
      } else if (override?.manualRefresh) {
        const note = data.sync_info?.note ?? "";
        if (note.includes("失败") || note.includes("未同步") || note.includes("配额")) {
          toast.warning(note);
        } else {
          toast.info("本地已是最新 K 线，无需额外拉取");
        }
      }
      if (override?.focusTime) {
        setFocusTime(override.focusTime);
      } else {
        setFocusTime(null);
      }
    } catch (err) {
      if (runSeqRef.current !== seq) return;
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      if (runSeqRef.current === seq) {
        setLoading(false);
        setSyncingLatest(false);
      }
    }
  };

  useEffect(() => {
    if (!activeStrategy) return;
    setParams((prev) => buildDefaultStrategyParams(strategies, activeStrategy.type, prev));
  }, [activeStrategy?.type, strategies]);

  const routeQuery = useMemo<QueryRecord>(() => {
    const defaultStrat = strategies[0]?.type ?? "vwap_reversion";
    const q: QueryRecord = {
      symbol: symbol.trim().toUpperCase() || undefined,
      period: period !== "1h" ? period : undefined,
      strategy: strategyType && strategyType !== defaultStrat ? strategyType : undefined,
      days: daysPreset !== "365" ? daysPreset : undefined,
      start: daysPreset === "custom" && startDate ? startDate : undefined,
      end: daysPreset === "custom" && endDate ? endDate : undefined,
      adjust: adjust !== "forward" ? adjust : undefined,
      session: session !== "intraday" ? session : undefined,
      capital: capital !== WORKBENCH_COMMON_DEFAULTS.capital ? capital : undefined,
      pos: positionPct !== WORKBENCH_COMMON_DEFAULTS.positionPct ? positionPct : undefined,
      yield: cashYield !== WORKBENCH_COMMON_DEFAULTS.cashYield ? cashYield : undefined,
      slippage: slippageBps !== WORKBENCH_COMMON_DEFAULTS.slippageBps ? slippageBps : undefined,
      tab: tableTab !== "roundtrips" ? tableTab : undefined,
      focus: focusTime ?? undefined,
    };
    if (activeStrategy) {
      for (const spec of activeStrategy.params) {
        const val = params[spec.name];
        if (val !== undefined && Number.isFinite(val) && val !== spec.default) {
          q[`p.${spec.name}`] = val;
        }
      }
    } else {
      for (const [k, v] of Object.entries(params)) {
        if (Number.isFinite(v)) q[`p.${k}`] = v;
      }
    }
    return q;
  }, [
    symbol,
    period,
    strategyType,
    strategies,
    activeStrategy,
    params,
    daysPreset,
    startDate,
    endDate,
    adjust,
    session,
    capital,
    positionPct,
    cashYield,
    slippageBps,
    tableTab,
    focusTime,
  ]);

  useTabQuerySync("backtest", active, routeQuery, (urlParams) => {
    hasAutoRunRef.current = true;
    const prefPatch = extractBacktestPrefsFromQuery(urlParams);
    if (Object.keys(prefPatch).length > 0) {
      updatePrefs(prefPatch);
    }

    const nextSym = urlParams.get("symbol")?.trim().toUpperCase() || symbol;
    const nextPeriod = prefPatch.period ?? period;
    const urlStrat = urlParams.get("strategy")?.trim();
    const nextStrat = urlStrat || strategies[0]?.type || strategyType;
    const urlOverrides = readPrefixedNumberParams(urlParams);
    const nextParams = buildDefaultStrategyParams(strategies, nextStrat, urlOverrides);
    const nextDays = prefPatch.daysPreset ?? daysPreset;
    const nextStart = nextDays === "custom" ? (prefPatch.startDate ?? startDate) : "";
    const nextEnd = nextDays === "custom" ? (prefPatch.endDate ?? endDate) : "";
    const nextAdjust = prefPatch.adjust ?? adjust;
    const nextSession = prefPatch.session ?? session;
    const nextCapital = prefPatch.capital ?? capital;
    const nextPositionPct = prefPatch.positionPct ?? positionPct;
    const nextCashYield = prefPatch.cashYield ?? cashYield;
    const nextSlippage = prefPatch.slippageBps ?? slippageBps;
    const nextTab = readEnumParam(urlParams, "tab", VALID_TABLE_TABS, "roundtrips");
    const rawFocus = readNumberParam(urlParams, "focus", Number.NaN);
    const nextFocus = Number.isFinite(rawFocus) && rawFocus > 0 ? rawFocus : undefined;

    setSymbol(nextSym);
    setStrategyType(nextStrat);
    setParams(nextParams);
    setTableTab(nextTab);

    void executeBacktest({
      symbol: nextSym,
      period: nextPeriod,
      strategyType: nextStrat,
      params: nextParams,
      focusTime: nextFocus,
      daysPreset: nextDays,
      startDate: nextStart,
      endDate: nextEnd,
      adjust: nextAdjust,
      session: nextSession,
      capital: nextCapital,
      positionPct: nextPositionPct,
      cashYield: nextCashYield,
      slippageBps: nextSlippage,
    });
  });

  useEffect(() => {
    if (hasAutoRunRef.current || strategies.length === 0) return;

    if (hasInitialUrlIntent) {
      hasAutoRunRef.current = true;
      const targetSym =
        initialUrlSymbol || cacheItems[0]?.symbol || universeSymbols[0]?.symbol || symbol;
      const validStrat = strategies.some((s) => s.type === strategyType)
        ? strategyType
        : strategies[0].type;
      const mergedParams = buildDefaultStrategyParams(strategies, validStrat, initialUrlParams);
      setSymbol(targetSym);
      setStrategyType(validStrat);
      setParams(mergedParams);
      void executeBacktest({
        symbol: targetSym,
        period,
        strategyType: validStrat,
        params: mergedParams,
        focusTime: initialUrlFocus,
        refreshLatest: true,
      });
      return;
    }

    if (cacheItems.length > 0) {
      hasAutoRunRef.current = true;
      const targetPeriod = period;
      const matched = cacheItems.find((c) => c.period === targetPeriod);
      const first = matched ?? cacheItems[0];
      const runPeriod = (matched ? targetPeriod : (first.period as Period)) || targetPeriod;
      const strat = strategies[0];
      const defParams = buildDefaultStrategyParams(strategies, strat.type);
      setSymbol(first.symbol);
      if (runPeriod !== targetPeriod) {
        setPref("period", runPeriod);
      }
      setStrategyType(strat.type);
      setParams(defParams);
      if (daysPreset === "custom" && !startDate) return;
      void executeBacktest({
        symbol: first.symbol,
        period: runPeriod,
        strategyType: strat.type,
        params: defParams,
        refreshLatest: true,
      });
    }
  }, [cacheItems, strategies]);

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
        <div className="flex items-center justify-between gap-2 border-b border-slate-800/80 pb-3">
          <div className="flex items-center gap-1.5 min-w-0">
            <SlidersIcon />
            <h2 className="text-xs font-semibold text-slate-100 whitespace-nowrap">回测参数配置</h2>
          </div>
          <span className="text-[10px] text-slate-500 whitespace-nowrap shrink-0">本地 DuckDB</span>
        </div>

        {/* Symbol & Period */}
        <div className="space-y-2.5">
          <div>
            <label className="block text-[11px] font-medium text-slate-400 mb-1">
              标的（支持按代码 / 名称搜索补全）
            </label>
            <SymbolInput
              value={symbol}
              symbolName={currentSymbolName}
              onChange={setSymbol}
              onSelectItem={(item) => {
                if (item.name) onResolveSymbolName?.(item.symbol, item.name);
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
                    onClick={() => setSymbol(item.symbol)}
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
                options={BACKTEST_PERIOD_OPTIONS}
                onChange={(v) => setPref("period", v)}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="K 线周期"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">复权口径</label>
              <Select
                value={adjust}
                options={BACKTEST_ADJUST_OPTIONS}
                onChange={(v) => setPref("adjust", v)}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="复权口径"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <TimeWindowSelect
              label="回测窗口"
              value={daysPreset}
              options={DAYS_PRESET_OPTIONS}
              onChange={(v) => setPref("daysPreset", v)}
              ariaLabel="回测窗口"
            />
            <div>
              <label className="block text-[11px] font-medium text-slate-400 mb-1">交易时段</label>
              <Select
                value={session}
                options={BACKTEST_SESSION_OPTIONS}
                onChange={(v) => setPref("session", v)}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="交易时段"
              />
            </div>
          </div>

          <CustomDateRangeRow
            visible={daysPreset === "custom"}
            startDate={startDate}
            endDate={endDate}
            onChange={(s, e) => updatePrefs({ startDate: s, endDate: e })}
          />
        </div>

        {/* Strategy & Dynamic Params (Every option has `?` beginner guide!) */}
        <div className="border-t border-slate-800/80 pt-3.5 space-y-2.5">
          <div>
            <div className="flex items-center justify-between mb-1">
              <div className="flex items-center gap-1">
                <label className="text-[11px] font-medium text-slate-400">策略模板</label>
                {activeStrategy && (
                  <HelpPopover
                    entry={getStrategyHelp(
                      activeStrategy.type,
                      activeStrategy.display_name,
                      activeStrategy.description
                    )}
                    size="xs"
                  />
                )}
              </div>
              {activeStrategy?.category && (
                <span
                  className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium border ${
                    activeStrategy.category === "macro"
                      ? "bg-amber-500/15 text-amber-300 border-amber-500/35"
                      : activeStrategy.category === "volume_price"
                      ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                      : activeStrategy.category === "ai"
                      ? "bg-indigo-500/15 text-indigo-300 border-indigo-500/35"
                      : "bg-slate-800 text-slate-400 border-slate-700"
                  }`}
                >
                  {activeStrategy.category === "ai" && <Sparkles className="w-3 h-3 shrink-0" />}
                  {activeStrategy.category === "macro"
                    ? "宏观资金"
                    : activeStrategy.category === "volume_price"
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
                ...strategyGroups.macro.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: "宏观",
                  help: getStrategyHelp(s.type, s.display_name, s.description),
                })),
                ...strategyGroups.volume_price.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: "量价",
                  help: getStrategyHelp(s.type, s.display_name, s.description),
                })),
                ...strategyGroups.ai.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  icon: <Sparkles className="w-3.5 h-3.5 text-indigo-300 shrink-0" />,
                  hint: "AI",
                  help: getStrategyHelp(s.type, s.display_name, s.description),
                })),
                ...strategyGroups.classic.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: "经典",
                  help: getStrategyHelp(s.type, s.display_name, s.description),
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
                    options={(aiStatus?.available_models ?? ["gemini-4-neon"]).map((m) => ({
                      value: m,
                      label: m,
                    }))}
                    onChange={setAiModel}
                    buttonClassName="px-2 py-1 text-[11px] bg-slate-950/90 font-mono-num"
                    ariaLabel="推理模型"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400 mb-1">思考档位</label>
                  <Select
                    value={aiThinking}
                    options={(
                      aiStatus?.available_thinking_levels ?? ["low", "medium", "high", "off"]
                    ).map((lv) => ({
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
            <StrategyParamsFields
              specs={activeStrategy.params}
              values={params}
              className="pt-1"
              onChange={(name, val) => setParams((prev) => ({ ...prev, [name]: val }))}
            />
          )}
        </div>

        {/* Capital, Position Cap, Cash Yield & Slippage */}
        <div className="border-t border-slate-800/80 pt-3.5 space-y-2.5">
          <div className="grid grid-cols-2 gap-2.5">
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">初始资金 (本币)</label>
              <NumberInput
                min={1000}
                step={10000}
                fallback={100000}
                value={capital}
                onChange={(v) => setPref("capital", v)}
                ariaLabel="初始资金 (本币)"
                className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">单边滑点 (bps)</label>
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
          </div>

          <div className="grid grid-cols-2 gap-2.5">
            <div>
              <label
                className="block text-[11px] text-slate-400 mb-1"
                title="单次建仓/目标仓位可动用的最大资金比例（10%~100%，默认 99.5% 预留 0.5% 手续费与滑点缓冲）"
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
              <label className="block text-[11px] text-slate-400 mb-1">空仓闲置收益</label>
              <Select
                value={String(cashYield)}
                options={BACKTEST_CASH_YIELD_OPTIONS}
                onChange={(v) => setPref("cashYield", Number(v))}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="空仓闲置收益"
              />
            </div>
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
            onChange={(e) => setPref("autoSync", e.target.checked)}
            className="h-4 w-4 accent-cyan-400 rounded cursor-pointer"
          />
        </label>

        {/* Action Buttons */}
        <div className="pt-1 space-y-2">
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={loading}
              onClick={() => void executeBacktest()}
              className="flex-1 inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-3.5 py-2.5 text-xs font-semibold text-slate-950 shadow-lg shadow-cyan-500/20 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
            >
              {loading && !syncingLatest ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Play className="w-3.5 h-3.5 fill-current" />
              )}
              {loading && !syncingLatest ? "回测计算中..." : "运行单标的回测"}
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={() => void executeBacktest({ refreshLatest: true, manualRefresh: true })}
              title="增量拉取最新 K 线并重新回测"
              className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/12 px-3 py-2.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/22 disabled:opacity-60 transition cursor-pointer shrink-0"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${syncingLatest ? "animate-spin" : ""}`} />
              {syncingLatest ? "同步中" : "同步最新"}
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2">
            {onOpenCompare && (
              <button
                type="button"
                onClick={onOpenCompare}
                className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/8 px-2.5 py-1.5 text-[11px] font-medium text-amber-200 hover:bg-amber-500/18 transition cursor-pointer"
              >
                <Trophy className="w-3.5 h-3.5 text-amber-400" />
                策略/标的横评
              </button>
            )}
            {onOpenResearch && (
              <button
                type="button"
                onClick={() =>
                  onOpenResearch({ symbol: symbol.trim().toUpperCase(), period })
                }
                className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2.5 py-1.5 text-[11px] font-medium text-slate-200 hover:bg-slate-800/80 transition cursor-pointer"
              >
                <LineChart className="w-3.5 h-3.5 text-cyan-400" />
                纯 K 线研究
              </button>
            )}
          </div>
        </div>
      </aside>

      {/* Main Research Workspace */}
      <div className="xl:col-span-9 space-y-5 min-w-0">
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

        {/* KPI Row (Each card includes `?` beginner explanation!) */}
        {summary && (
          <div className="grid grid-cols-2 md:grid-cols-3 2xl:grid-cols-6 gap-3">
            <KpiCard
              label="策略总收益"
              value={formatSignedPct(summary.total_return_pct)}
              sublabel={`B&H ${formatSignedPct(summary.buy_hold_return_pct)} · α ${formatSignedPct(summary.alpha_pct)}`}
              tone={summary.total_return_pct >= 0 ? "positive" : "negative"}
              icon={
                summary.total_return_pct >= 0 ? (
                  <ArrowUpRight className="w-3.5 h-3.5 text-emerald-400" />
                ) : (
                  <ArrowDownRight className="w-3.5 h-3.5 text-rose-400" />
                )
              }
              help={KPI_GLOSSARY.total_return}
            />
            <KpiCard
              label="夏普比率"
              value={summary.sharpe_ratio.toFixed(2)}
              sublabel={`Sortino ${summary.sortino_ratio.toFixed(2)} · Calmar ${summary.calmar_ratio.toFixed(2)}`}
              tone={
                summary.sharpe_ratio >= 1
                  ? "positive"
                  : summary.sharpe_ratio < 0
                  ? "negative"
                  : "accent"
              }
              icon={<TrendingUp className="w-3.5 h-3.5" />}
              help={KPI_GLOSSARY.sharpe}
            />
            <KpiCard
              label="最大回撤"
              value={`-${summary.max_drawdown_pct.toFixed(2)}%`}
              sublabel={`年化 ${formatSignedPct(summary.annualized_return_pct, 1)}`}
              tone="negative"
              icon={<Activity className="w-3.5 h-3.5" />}
              help={KPI_GLOSSARY.max_drawdown}
            />
            <KpiCard
              label="胜率 / 盈亏比"
              value={`${summary.win_rate_pct.toFixed(1)}%`}
              sublabel={`PF ${summary.profit_factor.toFixed(2)} · ${summary.closed_round_trips} 回合`}
              tone={summary.win_rate_pct >= 50 ? "positive" : "neutral"}
              icon={<BarChart3 className="w-3.5 h-3.5" />}
              help={KPI_GLOSSARY.win_rate}
            />
            <KpiCard
              label="最终净值"
              value={formatMoney(summary.final_equity, 0)}
              sublabel={`成交 ${summary.total_trades} 笔 · 拒单 ${summary.rejected_orders}`}
              tone={summary.final_equity >= summary.initial_capital ? "positive" : "negative"}
              help={KPI_GLOSSARY.final_equity}
            />
            <KpiCard
              label="摩擦成本"
              value={formatMoney(summary.total_fees + summary.total_slippage)}
              sublabel={`佣${summary.total_commission.toFixed(0)} 税${summary.total_stamp_duty.toFixed(0)} 滑${summary.total_slippage.toFixed(0)}`}
              tone="warning"
              icon={<ShieldAlert className="w-3.5 h-3.5" />}
              help={KPI_GLOSSARY.friction_cost}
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
              height={460}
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
              {loading
                ? "正在加载本地 Parquet 数据并执行回测..."
                : "选择左侧标的与策略参数，点击「运行单标的回测」开始深度复盘"}
            </p>
            <p className="text-xs text-slate-500">
              想一次性对比多个策略或筛选多只股票？可直接点击左侧导航的「策略与标的横评」。
            </p>
          </div>
        )}

        {/* Interactive Trade Ledger (Focused on Single-Backtest Review) */}
        {result && (
          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
              <div className="flex flex-wrap items-center gap-1.5">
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
              </div>

              {tableTab === "fills" && (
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

              {(tableTab === "roundtrips" || tableTab === "fills") && (
                <span className="text-[11px] text-slate-500">
                  点击任意行可将上方 K 线图瞬间定位至该成交位置
                </span>
              )}
            </div>

            <div className="overflow-x-auto max-h-[460px]">
              {tableTab === "roundtrips" && (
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
                            <td className="px-4 py-2.5 text-slate-300">
                              {formatIsoShort(rt.entry_ts, result.summary.timezone)}
                            </td>
                            <td className="px-4 py-2.5 text-slate-300">
                              {formatIsoShort(rt.exit_ts, result.summary.timezone)}
                            </td>
                            <td className="px-4 py-2.5 text-right text-slate-200">
                              {rt.quantity.toLocaleString()}
                            </td>
                            <td className="px-4 py-2.5 text-right text-slate-200">
                              {rt.entry_price.toFixed(3)} → {rt.exit_price.toFixed(3)}
                            </td>
                            <td className="px-4 py-2.5 text-right text-slate-400">
                              {rt.holding_minutes >= 60
                                ? `${(rt.holding_minutes / 60).toFixed(1)}h`
                                : `${rt.holding_minutes.toFixed(0)}m`}
                            </td>
                            <td
                              className={`px-4 py-2.5 text-right font-semibold ${
                                rt.pnl >= 0 ? "text-emerald-400" : "text-rose-400"
                              }`}
                            >
                              {rt.pnl >= 0 ? "+" : ""}
                              {formatMoney(rt.pnl)}
                            </td>
                            <td
                              className={`px-4 py-2.5 text-right ${
                                rt.return_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                              }`}
                            >
                              {formatSignedPct(rt.return_pct)}
                            </td>
                            <td className="px-4 py-2.5 text-right text-slate-400">
                              {rt.fees.toFixed(2)}
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              )}

              {tableTab === "fills" && (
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
                            <td className="px-4 py-2.5 text-slate-300">
                              {formatIsoShort(f.timestamp, result.summary.timezone)}
                            </td>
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
                            <td className="px-4 py-2.5 text-right text-slate-200">
                              {f.quantity.toLocaleString()}
                            </td>
                            <td className="px-4 py-2.5 text-right text-slate-100">
                              {f.price.toFixed(4)}
                            </td>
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

              {tableTab === "news" && (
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
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function SlidersIcon() {
  return (
    <span className="inline-flex h-6 w-6 items-center justify-center rounded-md bg-cyan-500/15 text-cyan-300">
      <Activity className="w-3.5 h-3.5" />
    </span>
  );
}
