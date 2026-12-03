import { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickChart,
  Layers,
  Loader2,
  Play,
  Plus,
  Sparkles,
  Trash2,
  Wallet,
} from "lucide-react";
import { EquityDrawdownChart } from "../components/charts/EquityDrawdownChart";
import { KlineChart } from "../components/charts/KlineChart";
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
import { api, formatIsoShort, formatMoney, formatSignedPct } from "../lib/api";
import {
  BACKTEST_ADJUST_OPTIONS,
  BACKTEST_CASH_YIELD_OPTIONS,
  BACKTEST_SESSION_OPTIONS,
  type BacktestCommonPrefs,
  DEFAULT_BACKTEST_COMMON_PREFS,
  buildBacktestDaysOptions,
  buildDefaultStrategyParams,
  ensurePeriodOption,
  extractBacktestPrefsFromQuery,
  updateBacktestCommonPrefs,
  useBacktestCommonPrefs,
} from "../lib/backtestPrefs";
import { KPI_GLOSSARY, getStrategyHelp } from "../lib/glossary";
import {
  type QueryRecord,
  getInitialTabParams,
  readPrefixedNumberParams,
  useTabQuerySync,
} from "../lib/router";
import type {
  BarPoint,
  IndicatorSeriesData,
  Period,
  PortfolioBacktestResponse,
  StrategyMeta,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];
const EMPTY_INDICATORS: Record<string, IndicatorSeriesData> = {};

const DEFAULT_PORTFOLIO_ALLOCS: AllocationDraft[] = [
  { id: "leg-1", symbol: "510300.SH", weight: 50 },
  { id: "leg-2", symbol: "159915.SZ", weight: 50 },
];

function parseAllocsParam(raw: string | null): AllocationDraft[] | null {
  if (!raw) return null;
  const rows: AllocationDraft[] = [];
  raw.split(",").forEach((entry, idx) => {
    const [symRaw, weightRaw] = entry.split(":");
    const sym = symRaw?.trim().toUpperCase() ?? "";
    const weight = Number(weightRaw);
    if (sym.length >= 3 && Number.isFinite(weight) && weight > 0) {
      rows.push({ id: `leg-url-${idx + 1}`, symbol: sym, weight });
    }
  });
  return rows.length > 0 ? rows : null;
}

function serializeAllocsParam(rows: AllocationDraft[]): string {
  return rows
    .map((r) => ({ sym: r.symbol.trim().toUpperCase(), w: Number(r.weight) }))
    .filter((r) => r.sym.length >= 3 && Number.isFinite(r.w) && r.w > 0)
    .map((r) => `${r.sym}:${r.w}`)
    .join(",");
}

interface PortfolioBacktestViewProps {
  active?: boolean;
  strategies: StrategyMeta[];
  symbolNames?: Record<string, string>;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

interface AllocationDraft {
  id: string;
  symbol: string;
  weight: number;
}

interface PortfolioPreset {
  id: string;
  label: string;
  hint: string;
  allocations: { symbol: string; weight: number }[];
  strategyType: string;
  params?: Record<string, number>;
}

const PORTFOLIO_PRESETS: PortfolioPreset[] = [
  {
    id: "macro_aw_300_cyb",
    label: "五维宏观全天候（50% 300 + 50% 创业板）",
    hint: "ERP+M1+社融+资金+剪刀差 · 14.5年穿越牛熊",
    allocations: [
      { symbol: "510300.SH", weight: 50 },
      { symbol: "159915.SZ", weight: 50 },
    ],
    strategyType: "macro_all_weather",
    params: {
      erp_threshold: 5.0,
      trend_ma_period: 60,
      use_flow_pillar: 1,
      delta_window: 20,
      buy_delta_pct: 0.15,
      exit_delta_pct: -0.1,
      severe_outflow_pct: -0.15,
      hold_days: 240,
    },
  },
  {
    id: "300_cyb_dual",
    label: "50% 沪深300 + 50% 创业板（双引擎甜点）",
    hint: "300脉冲 + MA60 · 近4年弹性极佳",
    allocations: [
      { symbol: "510300.SH", weight: 50 },
      { symbol: "159915.SZ", weight: 50 },
    ],
    strategyType: "etf_flow_regime",
    params: {
      delta_window: 20,
      buy_delta_pct: 0.15,
      exit_delta_pct: -0.1,
      severe_outflow_pct: -0.15,
      hold_days: 240,
      trend_ma_period: 60,
      pulse_weight: 0.5,
    },
  },
  {
    id: "300_star50_dual",
    label: "50% 沪深300 + 50% 科创50（稳健科技哑铃）",
    hint: "近6年最大回撤仅 ~16% · 行业互补",
    allocations: [
      { symbol: "510300.SH", weight: 50 },
      { symbol: "588000.SH", weight: 50 },
    ],
    strategyType: "etf_flow_regime",
    params: {
      delta_window: 20,
      buy_delta_pct: 0.15,
      exit_delta_pct: -0.1,
      severe_outflow_pct: -0.15,
      hold_days: 240,
      trend_ma_period: 60,
      pulse_weight: 0.5,
    },
  },
  {
    id: "trio_300_500_cyb",
    label: "均衡三剑客（300 + 500 + 创业板）",
    hint: "大中小盘全覆盖 · 五维宏观全天候",
    allocations: [
      { symbol: "510300.SH", weight: 34 },
      { symbol: "510500.SH", weight: 33 },
      { symbol: "159915.SZ", weight: 33 },
    ],
    strategyType: "macro_all_weather",
    params: {
      erp_threshold: 5.0,
      trend_ma_period: 60,
      use_flow_pillar: 1,
      delta_window: 20,
      buy_delta_pct: 0.15,
      exit_delta_pct: -0.1,
      severe_outflow_pct: -0.15,
      hold_days: 240,
    },
  },
];

const DAYS_OPTIONS: SelectOption<string>[] = buildBacktestDaysOptions("全部共同历史");

const REBALANCE_OPTIONS: SelectOption<string>[] = [
  { value: "0", label: "仅信号驱动（不定期再平衡）" },
  { value: "20", label: "月度再平衡（每 20 交易日）" },
  { value: "60", label: "季度再平衡（每 60 交易日）" },
  { value: "120", label: "半年度再平衡（每 120 交易日）" },
];

const PERIOD_OPTIONS: SelectOption<Period>[] = [
  { value: "day", label: "day (日线)" },
  { value: "week", label: "week (周线)" },
  { value: "1h", label: "1h" },
];

const PORTFOLIO_COMMON_DEFAULTS: BacktestCommonPrefs = {
  ...DEFAULT_BACKTEST_COMMON_PREFS,
  daysPreset: "all",
  startDate: "2023-01-01",
  period: "day",
};

export function PortfolioBacktestView({
  active = true,
  strategies,
  symbolNames,
  onResolveSymbolName,
  onDataChanged,
}: PortfolioBacktestViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("portfolio"), []);
  const initialPrefPatchRef = useRef(false);
  if (!initialPrefPatchRef.current) {
    initialPrefPatchRef.current = true;
    const patch = extractBacktestPrefsFromQuery(initialQuery);
    if (Object.keys(patch).length > 0) {
      updateBacktestCommonPrefs(patch);
    }
  }
  const initialUrlParams = useMemo(() => readPrefixedNumberParams(initialQuery), [initialQuery]);
  const initialUrlAllocs = useMemo(() => parseAllocsParam(initialQuery.get("allocs")), [initialQuery]);
  const initialUrlStrategy = initialQuery.get("strategy")?.trim() || "";

  const deterministicStrategies = useMemo(
    () => strategies.filter((s) => s.type !== "ai_fusion"),
    [strategies]
  );

  const [allocations, setAllocations] = useState<AllocationDraft[]>(
    () => initialUrlAllocs ?? DEFAULT_PORTFOLIO_ALLOCS
  );
  const [strategyType, setStrategyType] = useState<string>(
    () => initialUrlStrategy || "macro_all_weather"
  );
  const [params, setParams] = useState<Record<string, number>>(() =>
    buildDefaultStrategyParams(
      strategies,
      initialUrlStrategy || "macro_all_weather",
      initialUrlParams
    )
  );
  const { prefs, setPref, updatePrefs } = useBacktestCommonPrefs(PORTFOLIO_COMMON_DEFAULTS);
  const {
    period,
    daysPreset,
    startDate,
    endDate,
    rebalanceDays,
    rebalanceDrift,
    cashYield,
    capital,
    positionPct,
    slippageBps,
    adjust,
    session,
    autoSync,
  } = prefs;
  const periodOptions = useMemo(() => ensurePeriodOption(PERIOD_OPTIONS, period), [period]);

  const [loading, setLoading] = useState<boolean>(false);
  const [result, setResult] = useState<PortfolioBacktestResponse | null>(null);
  const [activePresetId, setActivePresetId] = useState<string>(
    () => (initialUrlAllocs || initialUrlStrategy ? "" : "macro_aw_300_cyb")
  );
  const [activeChartSymbol, setActiveChartSymbol] = useState<string>("");
  const [focusTime, setFocusTime] = useState<number | null>(null);
  const [selectedFillId, setSelectedFillId] = useState<string | null>(null);
  const [fillSymbolFilter, setFillSymbolFilter] = useState<string>("ALL");
  const [fillSideFilter, setFillSideFilter] = useState<"ALL" | "BUY" | "SELL">("ALL");
  const klineSectionRef = useRef<HTMLDivElement | null>(null);

  const activeStrategy = useMemo(
    () => deterministicStrategies.find((s) => s.type === strategyType) ?? deterministicStrategies[0],
    [deterministicStrategies, strategyType]
  );

  useEffect(() => {
    if (!activeStrategy) return;
    setParams((prev) => buildDefaultStrategyParams(strategies, activeStrategy.type, prev));
  }, [activeStrategy?.type, strategies]);

  const portfolioRouteQuery = useMemo<QueryRecord>(() => {
    const defaultAllocsStr = serializeAllocsParam(DEFAULT_PORTFOLIO_ALLOCS);
    const curAllocsStr = serializeAllocsParam(allocations);
    const q: QueryRecord = {
      allocs: curAllocsStr && curAllocsStr !== defaultAllocsStr ? curAllocsStr : undefined,
      strategy: strategyType !== "macro_all_weather" ? strategyType : undefined,
      period: period !== PORTFOLIO_COMMON_DEFAULTS.period ? period : undefined,
      days: daysPreset !== PORTFOLIO_COMMON_DEFAULTS.daysPreset ? daysPreset : undefined,
      start: daysPreset === "custom" && startDate ? startDate : undefined,
      end: daysPreset === "custom" && endDate ? endDate : undefined,
      rebalance:
        rebalanceDays !== PORTFOLIO_COMMON_DEFAULTS.rebalanceDays ? rebalanceDays : undefined,
      drift:
        rebalanceDays > 0 && rebalanceDrift !== PORTFOLIO_COMMON_DEFAULTS.rebalanceDrift
          ? rebalanceDrift
          : undefined,
      yield: cashYield !== PORTFOLIO_COMMON_DEFAULTS.cashYield ? cashYield : undefined,
      capital: capital !== PORTFOLIO_COMMON_DEFAULTS.capital ? capital : undefined,
      pos: positionPct !== PORTFOLIO_COMMON_DEFAULTS.positionPct ? positionPct : undefined,
      slippage: slippageBps !== PORTFOLIO_COMMON_DEFAULTS.slippageBps ? slippageBps : undefined,
      adjust: adjust !== PORTFOLIO_COMMON_DEFAULTS.adjust ? adjust : undefined,
      session: session !== PORTFOLIO_COMMON_DEFAULTS.session ? session : undefined,
    };
    if (activeStrategy) {
      for (const spec of activeStrategy.params) {
        const val = params[spec.name];
        if (val !== undefined && Number.isFinite(val) && val !== spec.default) {
          q[`p.${spec.name}`] = val;
        }
      }
    }
    return q;
  }, [
    allocations,
    strategyType,
    period,
    daysPreset,
    startDate,
    endDate,
    rebalanceDays,
    rebalanceDrift,
    cashYield,
    capital,
    positionPct,
    slippageBps,
    adjust,
    session,
    activeStrategy,
    params,
  ]);

  useTabQuerySync("portfolio", active, portfolioRouteQuery, (urlParams) => {
    const prefPatch = extractBacktestPrefsFromQuery(urlParams);
    if (Object.keys(prefPatch).length > 0) {
      updatePrefs(prefPatch);
    }
    const nextAllocs = parseAllocsParam(urlParams.get("allocs"));
    if (nextAllocs) {
      setAllocations(nextAllocs);
      setActivePresetId("");
    }
    const nextStrat = urlParams.get("strategy")?.trim();
    if (nextStrat) {
      setStrategyType(nextStrat);
      setParams(buildDefaultStrategyParams(strategies, nextStrat, readPrefixedNumberParams(urlParams)));
    }
  });

  const totalRawWeight = useMemo(
    () => allocations.reduce((acc, row) => acc + (Number(row.weight) > 0 ? Number(row.weight) : 0), 0),
    [allocations]
  );

  const runPortfolio = async (override?: {
    allocations?: { symbol: string; weight: number }[];
    strategyType?: string;
    params?: Record<string, number>;
  }) => {
    const targetAllocs = (override?.allocations ?? allocations)
      .map((a) => ({ symbol: a.symbol.trim().toUpperCase(), weight: Number(a.weight) }))
      .filter((a) => a.symbol.length >= 3 && a.weight > 0);
    if (targetAllocs.length === 0) {
      toast.error("请至少配置一个有效标的且权重 > 0");
      return;
    }
    const windowQuery = resolveTimeWindowQuery(daysPreset, startDate, endDate);
    if (!windowQuery.valid) {
      toast.warning("自定义区间请先选择起始日期");
      return;
    }

    const effStrategy = override?.strategyType ?? strategyType;
    const effParams = override?.params ?? params;

    setLoading(true);
    try {
      const data = await api.runPortfolioBacktest({
        allocations: targetAllocs,
        period,
        strategy_type: effStrategy,
        params: effParams,
        rebalance_days: rebalanceDays,
        rebalance_drift_threshold: rebalanceDrift,
        cash_yield_annual: cashYield,
        start: windowQuery.start,
        end: windowQuery.end,
        days: windowQuery.days,
        capital,
        position_pct: positionPct,
        slippage_bps: slippageBps,
        adjust,
        session,
        auto_sync: autoSync,
      });
      setResult(data);
      const firstSym = data.portfolio.assets[0]?.symbol ?? "";
      setActiveChartSymbol(firstSym);
      setFocusTime(null);
      setSelectedFillId(null);
      setFillSymbolFilter("ALL");
      if (data.portfolio.synced_symbols.length > 0) {
        onDataChanged?.();
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  const applyPreset = (preset: PortfolioPreset) => {
    setActivePresetId(preset.id);
    setAllocations(
      preset.allocations.map((a, idx) => ({
        id: `preset-${preset.id}-${idx}`,
        symbol: a.symbol,
        weight: a.weight,
      }))
    );
    setStrategyType(preset.strategyType);
    const nextParams = buildDefaultStrategyParams(strategies, preset.strategyType, preset.params);
    setParams(nextParams);
    void runPortfolio({
      allocations: preset.allocations,
      strategyType: preset.strategyType,
      params: nextParams,
    });
  };

  const getSymbolName = (sym: string) => symbolNames?.[sym.trim().toUpperCase()] ?? "";

  const summary = result?.summary;
  const port = result?.portfolio;
  const totalTargetInvestedPct = useMemo(
    () =>
      port
        ? port.assets.reduce((acc, a) => acc + a.latest_target_portfolio_pct, 0)
        : 0,
    [port]
  );

  const effectiveChartSymbol = useMemo(() => {
    if (!port || port.assets.length === 0) return "";
    if (activeChartSymbol && port.assets.some((a) => a.symbol === activeChartSymbol)) {
      return activeChartSymbol;
    }
    return port.assets[0].symbol;
  }, [port, activeChartSymbol]);

  const activeBars = useMemo<BarPoint[]>(() => {
    if (!port?.bars_by_symbol || !effectiveChartSymbol) return EMPTY_BARS;
    return port.bars_by_symbol[effectiveChartSymbol] ?? EMPTY_BARS;
  }, [port?.bars_by_symbol, effectiveChartSymbol]);

  const activeIndicators = useMemo<Record<string, IndicatorSeriesData>>(() => {
    if (!port?.indicators_by_symbol || !effectiveChartSymbol) return EMPTY_INDICATORS;
    return port.indicators_by_symbol[effectiveChartSymbol] ?? EMPTY_INDICATORS;
  }, [port?.indicators_by_symbol, effectiveChartSymbol]);

  const activeChartFills = useMemo(() => {
    if (!result || !effectiveChartSymbol) return [];
    return result.fills.filter((f) => (f.symbol ?? "").toUpperCase() === effectiveChartSymbol);
  }, [result, effectiveChartSymbol]);

  const filteredTableFills = useMemo(() => {
    if (!result) return [];
    return [...result.fills]
      .reverse()
      .filter((f) => {
        if (fillSymbolFilter !== "ALL" && (f.symbol ?? "").toUpperCase() !== fillSymbolFilter) {
          return false;
        }
        if (fillSideFilter !== "ALL" && f.side !== fillSideFilter) {
          return false;
        }
        return true;
      });
  }, [result, fillSymbolFilter, fillSideFilter]);

  const jumpToFill = (fillId: string, sym: string | undefined, time: number) => {
    if (sym) setActiveChartSymbol(sym.toUpperCase());
    setSelectedFillId(fillId);
    setFocusTime(time);
    klineSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  return (
    <div className="space-y-4">
      {/* Quick Presets Strip */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-3.5">
        <div className="flex items-center justify-between gap-2 mb-2.5">
          <div className="flex items-center gap-2">
            <Sparkles className="w-4 h-4 text-amber-400" />
            <span className="text-xs font-semibold text-slate-200">
              一键组合模板（共享资金池 · 真实 T+1 调仓 · 含分红复权）
            </span>
          </div>
          <span className="text-[11px] text-slate-500">点击即刻回测</span>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2">
          {PORTFOLIO_PRESETS.map((p) => (
            <button
              key={p.id}
              type="button"
              onClick={() => applyPreset(p)}
              disabled={loading}
              className={`text-left rounded-lg border px-3 py-2 transition cursor-pointer ${
                activePresetId === p.id
                  ? "border-cyan-500/50 bg-cyan-500/12 text-cyan-100"
                  : "border-slate-800 bg-slate-900/60 text-slate-300 hover:border-slate-700 hover:text-slate-100"
              }`}
            >
              <div className="text-xs font-medium leading-snug">{p.label}</div>
              <div className="text-[10.5px] text-slate-400 mt-0.5">{p.hint}</div>
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
        {/* Left Control Rail */}
        <aside className="xl:col-span-4 rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-4 xl:sticky xl:top-20">
          <div className="flex items-center justify-between border-b border-slate-800/80 pb-3">
            <div className="flex items-center gap-2">
              <Layers className="w-4 h-4 text-cyan-400" />
              <h2 className="text-sm font-semibold text-slate-100">多标的篮子配置</h2>
            </div>
            <button
              type="button"
              onClick={() => {
                setActivePresetId("");
                setAllocations((prev) => [
                  ...prev,
                  { id: `leg-${Date.now()}`, symbol: "510500.SH", weight: 25 },
                ]);
              }}
              className="inline-flex items-center gap-1 text-[11px] px-2 py-1 rounded border border-slate-700 bg-slate-900 text-slate-200 hover:border-cyan-500/50 hover:text-cyan-200 cursor-pointer"
            >
              <Plus className="w-3 h-3" />
              添加标的
            </button>
          </div>

          {/* Basket Allocation Rows */}
          <div className="space-y-2">
            {allocations.map((row) => {
              const normPct =
                totalRawWeight > 0 && row.weight > 0
                  ? ((row.weight / totalRawWeight) * 100).toFixed(0)
                  : "0";
              return (
                <div
                  key={row.id}
                  className="grid grid-cols-12 gap-2 items-center rounded-lg border border-slate-800/90 bg-slate-900/55 p-2"
                >
                  <div className="col-span-7">
                    <SymbolInput
                      value={row.symbol}
                      symbolName={getSymbolName(row.symbol)}
                      onChange={(val) => {
                        setActivePresetId("");
                        setAllocations((prev) =>
                          prev.map((x) => (x.id === row.id ? { ...x, symbol: val } : x))
                        );
                      }}
                      onSelectItem={(item) => {
                        if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                      }}
                      placeholder="如 510300.SH / 159915.SZ"
                    />
                  </div>
                  <div className="col-span-3">
                    <div className="relative">
                      <input
                        type="number"
                        min={1}
                        max={100}
                        step={5}
                        value={row.weight}
                        onChange={(e) => {
                          setActivePresetId("");
                          const v = Math.max(0, Number(e.target.value));
                          setAllocations((prev) =>
                            prev.map((x) => (x.id === row.id ? { ...x, weight: v } : x))
                          );
                        }}
                        className="w-full rounded-md border border-slate-700/80 bg-slate-950/90 px-2 py-1.5 pr-6 text-xs font-mono-num text-slate-100 focus:outline-none focus:border-cyan-500/60"
                        aria-label="目标权重"
                      />
                      <span className="absolute right-2 top-1/2 -translate-y-1/2 text-[10px] text-slate-500">
                        {normPct}%
                      </span>
                    </div>
                  </div>
                  <div className="col-span-2 flex justify-end">
                    <button
                      type="button"
                      disabled={allocations.length <= 1}
                      onClick={() => {
                        setActivePresetId("");
                        setAllocations((prev) => prev.filter((x) => x.id !== row.id));
                      }}
                      className="p-1.5 rounded text-slate-500 hover:text-rose-400 hover:bg-rose-500/10 disabled:opacity-30 cursor-pointer"
                      title="移除该标的"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Strategy & Params */}
          <div className="border-t border-slate-800/80 pt-3.5 space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1">
                <label className="text-[11px] font-medium text-slate-400">组合统一策略</label>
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
              <span className="text-[10px] text-amber-300/90 bg-amber-500/10 border border-amber-500/25 px-1.5 py-0.5 rounded">
                每只标的独立评估信号
              </span>
            </div>
            <Select
              value={strategyType}
              options={deterministicStrategies.map((s) => ({
                value: s.type,
                label: s.display_name,
                hint:
                  s.category === "macro"
                    ? "宏观"
                    : s.category === "volume_price"
                    ? "量价"
                    : "经典",
                help: getStrategyHelp(s.type, s.display_name, s.description),
              }))}
              onChange={(nextType) => {
                setActivePresetId("");
                setStrategyType(nextType);
                setParams(buildDefaultStrategyParams(strategies, nextType));
              }}
              ariaLabel="组合统一策略"
            />

            {activeStrategy && (
              <StrategyParamsFields
                specs={activeStrategy.params}
                values={params}
                className="pt-1"
                onChange={(name, val) => {
                  setActivePresetId("");
                  setParams((prev) => ({ ...prev, [name]: val }));
                }}
              />
            )}
          </div>

          {/* Portfolio Execution Params */}
          <div className="border-t border-slate-800/80 pt-3.5 space-y-2.5">
            <div className="grid grid-cols-2 gap-2">
              <TimeWindowSelect
                label="回测窗口"
                labelClassName="block text-[11px] text-slate-400 mb-1"
                value={daysPreset}
                options={DAYS_OPTIONS}
                onChange={(v) => setPref("daysPreset", v)}
                ariaLabel="回测窗口"
              />
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">K 线周期</label>
                <Select
                  value={period}
                  options={periodOptions}
                  onChange={(v) => setPref("period", v)}
                  buttonClassName="px-2.5 py-1.5 font-mono-num"
                  ariaLabel="K 线周期"
                />
              </div>
            </div>

            <CustomDateRangeRow
              visible={daysPreset === "custom"}
              startDate={startDate}
              endDate={endDate}
              onChange={(s, e) => updatePrefs({ startDate: s, endDate: e })}
              hint="可分别点选起/止日，或在右侧 K 线图点「框选区间」/ Shift+拖拽"
            />

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">复权口径</label>
                <Select
                  value={adjust}
                  options={BACKTEST_ADJUST_OPTIONS}
                  onChange={(v) => setPref("adjust", v)}
                  buttonClassName="px-2.5 py-1.5"
                  ariaLabel="复权口径"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">交易时段</label>
                <Select
                  value={session}
                  options={BACKTEST_SESSION_OPTIONS}
                  onChange={(v) => setPref("session", v)}
                  buttonClassName="px-2.5 py-1.5"
                  ariaLabel="交易时段"
                />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">周期再平衡</label>
                <Select
                  value={String(rebalanceDays)}
                  options={REBALANCE_OPTIONS}
                  onChange={(v) => setPref("rebalanceDays", Number(v))}
                  buttonClassName="px-2.5 py-1.5"
                  ariaLabel="周期再平衡"
                />
              </div>
              <div>
                <label
                  className="block text-[11px] text-slate-400 mb-1"
                  title="周期再平衡日触发调仓所需的最小仓位偏离幅度（0%~50%，默认 2%）"
                >
                  再平衡偏离阈值 (%)
                </label>
                <NumberInput
                  min={0}
                  max={50}
                  step={0.5}
                  fallback={2}
                  disabled={rebalanceDays === 0}
                  value={Number((rebalanceDrift * 100).toFixed(2))}
                  onChange={(v) => setPref("rebalanceDrift", Math.round(v * 100) / 10000)}
                  ariaLabel="再平衡偏离阈值 (%)"
                  className="w-full rounded-md border border-slate-700/80 bg-slate-950/90 px-2.5 py-1.5 text-xs font-mono-num text-slate-100 disabled:opacity-45 disabled:cursor-not-allowed"
                />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label
                  className="block text-[11px] text-slate-400 mb-1"
                  title="组合可动用的最大资金比例（10%~100%，默认 99.5% 预留 0.5% 手续费与滑点缓冲）"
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
                  className="w-full rounded-md border border-slate-700/80 bg-slate-950/90 px-2.5 py-1.5 text-xs font-mono-num text-slate-100"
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

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">初始资金</label>
                <NumberInput
                  min={1000}
                  step={10000}
                  fallback={100000}
                  value={capital}
                  onChange={(v) => setPref("capital", v)}
                  ariaLabel="初始资金"
                  className="w-full rounded-md border border-slate-700/80 bg-slate-950/90 px-2.5 py-1.5 text-xs font-mono-num text-slate-100"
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
                  className="w-full rounded-md border border-slate-700/80 bg-slate-950/90 px-2.5 py-1.5 text-xs font-mono-num text-slate-100"
                />
              </div>
            </div>

            <label className="flex items-center gap-2 text-[11px] text-slate-400 cursor-pointer pt-0.5">
              <input
                type="checkbox"
                checked={autoSync}
                onChange={(e) => setPref("autoSync", e.target.checked)}
                className="rounded border-slate-700 bg-slate-900"
              />
              缓存缺失时自动拉取缺失标的 K 线
            </label>

            <button
              type="button"
              onClick={() => void runPortfolio()}
              disabled={loading}
              className="w-full mt-2 inline-flex items-center justify-center gap-2 rounded-lg bg-cyan-500 hover:bg-cyan-400 disabled:opacity-50 text-slate-950 font-semibold text-xs py-2.5 transition cursor-pointer"
            >
              {loading ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin" />
                  正在运行多标的组合回测...
                </>
              ) : (
                <>
                  <Play className="w-3.5 h-3.5 fill-current" />
                  运行多标的组合回测
                </>
              )}
            </button>
          </div>
        </aside>

        {/* Right Results Workspace */}
        <div className="xl:col-span-8 space-y-4">
          {!result && !loading && (
            <div className="rounded-xl border border-dashed border-slate-800 bg-[#0d1424]/70 p-10 text-center space-y-2">
              <Layers className="w-8 h-8 text-cyan-400/80 mx-auto" />
              <div className="text-sm font-medium text-slate-200">
                点击上方一键模板，或自定义左侧资产权重后运行组合回测
              </div>
              <p className="text-xs text-slate-400 max-w-md mx-auto">
                支持共享资金池、A 股 100 股整手与 T+1 约束、多档动态仓位（按策略支持 0%~100% 等权或双引擎分档）以及周期再平衡。
              </p>
            </div>
          )}

          {summary && port && (
            <>
              {/* KPI Summary Strip */}
              <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
                <KpiCard
                  label="组合总收益率"
                  value={formatSignedPct(summary.total_return_pct)}
                  sublabel={`加权买入持有 ${formatSignedPct(summary.buy_hold_return_pct)}`}
                  tone={summary.total_return_pct >= 0 ? "positive" : "negative"}
                  help={KPI_GLOSSARY.total_return_pct}
                />
                <KpiCard
                  label="年化收益率 (CAGR)"
                  value={formatSignedPct(summary.annualized_return_pct)}
                  sublabel={`超额 Alpha ${formatSignedPct(summary.alpha_pct)}`}
                  tone={summary.annualized_return_pct >= 0 ? "positive" : "negative"}
                  help={KPI_GLOSSARY.annualized_return_pct}
                />
                <KpiCard
                  label="组合最大回撤"
                  value={`-${Math.abs(summary.max_drawdown_pct).toFixed(2)}%`}
                  sublabel={`卡玛比率 ${summary.calmar_ratio.toFixed(2)}`}
                  tone="negative"
                  help={KPI_GLOSSARY.max_drawdown_pct}
                />
                <KpiCard
                  label="夏普比率"
                  value={summary.sharpe_ratio.toFixed(2)}
                  sublabel={`索提诺 ${summary.sortino_ratio.toFixed(2)}`}
                  tone={summary.sharpe_ratio >= 0.5 ? "positive" : "neutral"}
                  help={KPI_GLOSSARY.sharpe_ratio}
                />
                <KpiCard
                  label="平均股票总仓位"
                  value={`${port.avg_total_exposure_pct.toFixed(1)}%`}
                  sublabel={`空仓货基 ${(port.cash_yield_annual * 100).toFixed(1)}% 年化`}
                  tone="accent"
                />
                <KpiCard
                  label="期末总资产"
                  value={formatMoney(summary.final_equity)}
                  sublabel={`调仓 ${summary.total_trades} 笔 · 费用 ${summary.total_fees.toFixed(0)}`}
                  tone="neutral"
                />
              </div>

              {/* Latest Actionable Target Weights Card */}
              <div className="rounded-xl border border-cyan-500/30 bg-cyan-500/6 p-4 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Wallet className="w-4 h-4 text-cyan-300" />
                    <h3 className="text-xs font-semibold text-cyan-100">
                      最新一期建议目标仓位（截至 {summary.end_ts ? summary.end_ts.slice(0, 10) : "最新"} · 适合 A 股 SIGNAL_ONLY 手工跟单）
                    </h3>
                  </div>
                  <span className="text-xs font-mono-num text-cyan-200">
                    股票合计 {totalTargetInvestedPct.toFixed(1)}% · 现金/货基{" "}
                    {Math.max(0, 100 - totalTargetInvestedPct).toFixed(1)}%
                  </span>
                </div>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                  {port.assets.map((a) => (
                    <div
                      key={a.symbol}
                      className="rounded-lg border border-slate-800/90 bg-slate-950/75 px-3 py-2.5 flex items-center justify-between gap-3"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 min-w-0">
                          {getSymbolName(a.symbol) ? (
                            <>
                              <span className="text-xs font-semibold text-slate-100 truncate">
                                {getSymbolName(a.symbol)}
                              </span>
                              <span className="font-mono-num text-[11px] text-slate-400 shrink-0">
                                {a.symbol}
                              </span>
                            </>
                          ) : (
                            <span className="font-mono-num text-xs font-semibold text-slate-100">
                              {a.symbol}
                            </span>
                          )}
                          <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 font-mono-num shrink-0">
                            配比 {(a.allocation_weight * 100).toFixed(0)}%
                          </span>
                        </div>
                        <div className="text-[11px] text-slate-400 truncate mt-1" title={a.latest_reason}>
                          {a.latest_reason}
                        </div>
                      </div>
                      <div className="text-right shrink-0">
                        <div className="text-sm font-mono-num font-bold text-cyan-300">
                          {a.latest_target_portfolio_pct.toFixed(1)}%
                        </div>
                        <div className="text-[10px] text-slate-500 font-mono-num">
                          信号 {(a.latest_signal_weight * 100).toFixed(0)}%
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Equity & Drawdown Curve */}
              <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                  <div>
                    <h3 className="text-xs font-semibold text-slate-100">
                      组合净值曲线 vs 加权买入持有基准 · 动态回撤
                    </h3>
                    <p className="text-[11px] text-slate-500 mt-0.5">
                      区间：{summary.start_ts?.slice(0, 10)} ~ {summary.end_ts?.slice(0, 10)} · 共{" "}
                      {summary.bars_count} 个交易日
                    </p>
                  </div>
                </div>
                <EquityDrawdownChart
                  equityCurve={result.equity_curve}
                  initialCapital={summary.initial_capital}
                  height={330}
                />
              </div>

              {/* Per-Asset Interactive K-line + Buy/Sell Markers */}
              {effectiveChartSymbol && activeBars.length > 0 && (
                <div
                  ref={klineSectionRef}
                  className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <CandlestickChart className="w-4 h-4 text-cyan-400" />
                      <div>
                        <h3 className="text-xs font-semibold text-slate-100">
                          分标的 K 线买卖点与宏观指标复盘（点击下方成交行可平滑定位）
                        </h3>
                        <p className="text-[11px] text-slate-500">
                          当前展示：
                          {getSymbolName(effectiveChartSymbol)
                            ? `${getSymbolName(effectiveChartSymbol)} (${effectiveChartSymbol})`
                            : effectiveChartSymbol}{" "}
                          · 买入{" "}
                          <span className="text-emerald-400 font-mono-num">
                            {activeChartFills.filter((f) => f.side === "BUY").length}
                          </span>{" "}
                          笔 / 卖出{" "}
                          <span className="text-rose-400 font-mono-num">
                            {activeChartFills.filter((f) => f.side === "SELL").length}
                          </span>{" "}
                          笔
                        </p>
                      </div>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {port.assets.map((a) => {
                        const active = a.symbol === effectiveChartSymbol;
                        return (
                          <button
                            key={a.symbol}
                            type="button"
                            onClick={() => {
                              setActiveChartSymbol(a.symbol);
                              setFocusTime(null);
                            }}
                            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] border transition cursor-pointer ${
                              active
                                ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/50 font-semibold"
                                : "bg-slate-900/70 text-slate-300 border-slate-800 hover:border-slate-700 hover:text-slate-100"
                            }`}
                          >
                            {getSymbolName(a.symbol) ? (
                              <>
                                <span>{getSymbolName(a.symbol)}</span>
                                <span className="font-mono-num text-[10.5px] opacity-75">{a.symbol}</span>
                              </>
                            ) : (
                              <span className="font-mono-num">{a.symbol}</span>
                            )}
                            <span className="text-[10px] font-mono-num opacity-75">
                              ({a.trades}笔)
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <KlineChart
                    symbol={effectiveChartSymbol}
                    symbolName={getSymbolName(effectiveChartSymbol)}
                    period={summary.period}
                    timezone={summary.timezone}
                    bars={activeBars}
                    fills={activeChartFills}
                    indicators={activeIndicators}
                    focusTime={focusTime}
                    height={430}
                    onSelectDateRange={(s, e) => {
                      updatePrefs({ daysPreset: "custom", startDate: s, endDate: e });
                      toast.info(`已更新组合起止区间：${s} → ${e}，可点击运行回测`);
                    }}
                  />
                </div>
              )}

              {/* Per-Asset Breakdown Table */}
              <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 overflow-x-auto">
                <div className="flex items-center justify-between mb-3">
                  <h3 className="text-xs font-semibold text-slate-100">分标的持仓与基准表现拆解</h3>
                  <span className="text-[11px] text-slate-500">点击任意行切换上方 K 线图</span>
                </div>
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-slate-800 text-slate-400 text-[11px]">
                      <th className="text-left py-2 pr-3">标的</th>
                      <th className="text-right py-2 px-2">篮子配比</th>
                      <th className="text-right py-2 px-2">平均占总资产</th>
                      <th className="text-right py-2 px-2">期末持仓权重</th>
                      <th className="text-right py-2 px-2">标的买入持有</th>
                      <th className="text-right py-2 px-2">调仓笔数</th>
                      <th className="text-right py-2 pl-2">累计费用</th>
                    </tr>
                  </thead>
                  <tbody>
                    {port.assets.map((a) => (
                      <tr
                        key={a.symbol}
                        onClick={() => {
                          setActiveChartSymbol(a.symbol);
                          setFocusTime(null);
                          klineSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
                        }}
                        className={`border-b border-slate-800/60 cursor-pointer transition ${
                          a.symbol === effectiveChartSymbol
                            ? "bg-cyan-500/10"
                            : "hover:bg-slate-900/40"
                        }`}
                      >
                        <td className="py-2 pr-3">
                          {getSymbolName(a.symbol) ? (
                            <div>
                              <div className="font-medium text-slate-100">{getSymbolName(a.symbol)}</div>
                              <div className="font-mono-num text-[11px] text-slate-500">{a.symbol}</div>
                            </div>
                          ) : (
                            <span className="font-mono-num text-slate-100">{a.symbol}</span>
                          )}
                        </td>
                        <td className="py-2 px-2 text-right font-mono-num text-slate-300">
                          {(a.allocation_weight * 100).toFixed(1)}%
                        </td>
                        <td className="py-2 px-2 text-right font-mono-num text-slate-300">
                          {a.avg_exposure_pct.toFixed(1)}%
                        </td>
                        <td className="py-2 px-2 text-right font-mono-num text-cyan-300">
                          {a.final_weight_pct.toFixed(1)}%
                        </td>
                        <td
                          className={`py-2 px-2 text-right font-mono-num ${
                            a.buy_hold_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {formatSignedPct(a.buy_hold_return_pct)}
                        </td>
                        <td className="py-2 px-2 text-right font-mono-num text-slate-300">{a.trades}</td>
                        <td className="py-2 pl-2 text-right font-mono-num text-slate-400">
                          {a.total_fees.toFixed(1)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              {/* Recent Rebalance Fills */}
              <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 overflow-x-auto">
                <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
                  <h3 className="text-xs font-semibold text-slate-100">
                    组合调仓成交明细（显示 {Math.min(filteredTableFills.length, 60)} / 筛选后{" "}
                    {filteredTableFills.length} 笔 · 点击行定位 K 线买卖点）
                  </h3>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <div className="inline-flex rounded-md bg-slate-900 p-0.5 border border-slate-800">
                      {["ALL", ...port.assets.map((a) => a.symbol)].map((symOpt) => (
                        <button
                          key={symOpt}
                          type="button"
                          onClick={() => setFillSymbolFilter(symOpt)}
                          className={`px-2 py-0.5 rounded text-[10.5px] font-mono-num cursor-pointer ${
                            fillSymbolFilter === symOpt
                              ? "bg-cyan-500/20 text-cyan-200"
                              : "text-slate-400 hover:text-slate-200"
                          }`}
                        >
                          {symOpt === "ALL" ? "全部标的" : symOpt}
                        </button>
                      ))}
                    </div>
                    <div className="inline-flex rounded-md bg-slate-900 p-0.5 border border-slate-800">
                      {(["ALL", "BUY", "SELL"] as const).map((sOpt) => (
                        <button
                          key={sOpt}
                          type="button"
                          onClick={() => setFillSideFilter(sOpt)}
                          className={`px-2 py-0.5 rounded text-[10.5px] cursor-pointer ${
                            fillSideFilter === sOpt
                              ? "bg-slate-700 text-slate-100"
                              : "text-slate-400 hover:text-slate-200"
                          }`}
                        >
                          {sOpt === "ALL" ? "全部方向" : sOpt === "BUY" ? "买入" : "卖出"}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-slate-800 text-slate-400 text-[11px]">
                      <th className="text-left py-2 pr-2">时间</th>
                      <th className="text-left py-2 px-2">标的</th>
                      <th className="text-left py-2 px-2">方向</th>
                      <th className="text-right py-2 px-2">成交价</th>
                      <th className="text-right py-2 px-2">数量</th>
                      <th className="text-left py-2 pl-2">原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredTableFills.slice(0, 60).map((f) => (
                      <tr
                        key={f.fill_id}
                        onClick={() => jumpToFill(f.fill_id, f.symbol, f.time)}
                        className={`border-b border-slate-800/50 cursor-pointer transition ${
                          selectedFillId === f.fill_id
                            ? "bg-cyan-500/15"
                            : "hover:bg-slate-900/50"
                        }`}
                      >
                        <td className="py-1.5 pr-2 font-mono-num text-slate-400 whitespace-nowrap">
                          {formatIsoShort(f.timestamp)}
                        </td>
                        <td className="py-1.5 px-2 font-mono-num text-slate-200 whitespace-nowrap">
                          {f.symbol ?? "—"}
                        </td>
                        <td className="py-1.5 px-2 whitespace-nowrap">
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-semibold ${
                              f.side === "BUY"
                                ? "bg-emerald-500/15 text-emerald-300"
                                : "bg-rose-500/15 text-rose-300"
                            }`}
                          >
                            {f.side}
                          </span>
                        </td>
                        <td className="py-1.5 px-2 text-right font-mono-num text-slate-200">
                          {f.price.toFixed(4)}
                        </td>
                        <td className="py-1.5 px-2 text-right font-mono-num text-slate-300">
                          {f.quantity.toLocaleString()}
                        </td>
                        <td className="py-1.5 pl-2 text-slate-400 max-w-xs truncate" title={f.reason}>
                          {f.reason}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
