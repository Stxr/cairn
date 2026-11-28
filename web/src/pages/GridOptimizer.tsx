import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, Flame, Grid3X3, Loader2, Sparkles } from "lucide-react";
import { GridHeatmapChart } from "../components/charts/GridHeatmapChart";
import { DateRangePicker } from "../components/ui/DatePicker";
import { HelpPopover } from "../components/ui/HelpPopover";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import { toast } from "../components/ui/Toast";
import { api, formatSignedPct } from "../lib/api";
import { getStrategyHelp } from "../lib/glossary";
import {
  getInitialTabParams,
  readDateParam,
  readEnumParam,
  useTabQuerySync,
} from "../lib/router";
import type {
  AdjustMode,
  CacheItem,
  GridCell,
  GridSearchResponse,
  Period,
  StrategyMeta,
  TradeSessionFilter,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

const VALID_GRID_PERIODS: readonly Period[] = ["1m", "5m", "15m", "30m", "1h", "day"];
const VALID_GRID_DAYS = ["all", "7", "15", "30", "90", "365", "1095", "2920", "custom"] as const;

interface GridOptimizerProps {
  active?: boolean;
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  strategies: StrategyMeta[];
  onLoadPreset: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

const OBJECTIVE_LABELS: Record<string, string> = {
  sharpe_ratio: "夏普比率 (Sharpe)",
  total_return_pct: "总收益率 (%)",
  sortino_ratio: "索提诺比率 (Sortino)",
  calmar_ratio: "卡玛比率 (Calmar)",
  profit_factor: "盈亏比 (Profit Factor)",
  win_rate_pct: "胜率 (%)",
  max_drawdown_pct: "最小最大回撤 (%)",
};

const GRID_PERIOD_OPTIONS: SelectOption<Period>[] = (["1m", "5m", "15m", "30m", "1h", "day"] as Period[]).map((p) => ({
  value: p,
  label: p,
}));

const GRID_DAYS_OPTIONS: SelectOption<string>[] = [
  { value: "all", label: "全部本地缓存" },
  { value: "7", label: "近 7 天" },
  { value: "15", label: "近 15 天" },
  { value: "30", label: "近 30 天" },
  { value: "90", label: "近 90 天" },
  { value: "365", label: "近 1 年", hint: "365 天" },
  { value: "1095", label: "近 3 年", hint: "1095 天" },
  { value: "2920", label: "近 8 年", hint: "2920 天" },
  { value: "custom", label: "自定义起止日期" },
];

const GRID_ADJUST_OPTIONS: SelectOption<AdjustMode>[] = [
  { value: "forward", label: "动态前复权" },
  { value: "none", label: "原始不复权" },
];

const OBJECTIVE_OPTIONS: SelectOption<string>[] = Object.entries(OBJECTIVE_LABELS).map(([k, label]) => ({
  value: k,
  label,
}));

function parseNumberList(raw: string): number[] {
  return raw
    .split(/[,\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n));
}

function defaultAxisValues(strategyType: string, paramName: string): string {
  const presets: Record<string, Record<string, string>> = {
    vwap_reversion: {
      band_std: "1.2, 1.5, 1.8, 2.0, 2.3, 2.6",
      exit_std: "0.0, 0.3, 0.5, 0.8, 1.0",
      min_rvol: "0.8, 1.0, 1.2, 1.5, 1.8",
      vol_ma_period: "10, 15, 20, 30",
      min_bars: "5, 10, 15, 20",
    },
    vpa_breakout: {
      breakout_period: "10, 15, 20, 30, 40",
      exit_period: "5, 8, 10, 15, 20",
      min_rvol: "1.0, 1.2, 1.4, 1.6, 2.0",
      min_cmf: "0.0, 0.03, 0.05, 0.08, 0.12",
      cmf_period: "10, 15, 20, 30",
    },
    mfi_flow: {
      oversold: "18, 22, 25, 30, 35",
      overbought: "70, 75, 78, 82, 86",
      mfi_period: "10, 14, 18, 24",
      trend_ema: "20, 30, 45, 60",
      min_rvol: "0.8, 1.0, 1.2, 1.5",
    },
    ema_cross: {
      fast_period: "5, 7, 9, 12, 15, 18",
      slow_period: "15, 21, 26, 34, 45, 60",
      min_vol_ratio: "0, 0.8, 1.0, 1.2, 1.5",
      vol_ma_period: "10, 15, 20, 30",
    },
    rsi_reversion: {
      oversold: "20, 25, 30, 35, 40",
      overbought: "60, 65, 70, 75, 80",
      rsi_period: "7, 10, 14, 21",
      bb_std: "1.5, 1.8, 2.0, 2.2, 2.5",
      bb_period: "15, 20, 25, 30",
    },
    orb_breakout: {
      opening_minutes: "5, 10, 15, 20, 30, 45",
      vol_multiplier: "0.8, 1.0, 1.2, 1.5, 2.0",
    },
  };
  return presets[strategyType]?.[paramName] ?? "10, 15, 20, 25";
}

export function GridOptimizer({
  active = true,
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  onLoadPreset,
  onResolveSymbolName,
  onDataChanged,
}: GridOptimizerProps) {
  const initialQuery = useMemo(() => getInitialTabParams("grid"), []);
  const pendingAxisRef = useRef<{ x?: string; y?: string } | null>(
    initialQuery.has("x") || initialQuery.has("y")
      ? { x: initialQuery.get("x")?.trim() || undefined, y: initialQuery.get("y")?.trim() ?? undefined }
      : null
  );

  const [symbol, setSymbol] = useState<string>(
    () =>
      initialQuery.get("symbol")?.trim().toUpperCase() ||
      cacheItems[0]?.symbol ||
      universeSymbols[0]?.symbol ||
      "700.HK"
  );
  const getSymbolName = (sym: string): string => symbolNames?.[sym.trim().toUpperCase()] ?? "";
  const currentSymbolName = getSymbolName(symbol);
  const [period, setPeriod] = useState<Period>(() =>
    readEnumParam<Period>(initialQuery, "period", VALID_GRID_PERIODS, "1h")
  );
  const [adjust, setAdjust] = useState<AdjustMode>(() =>
    readEnumParam<AdjustMode>(initialQuery, "adjust", ["forward", "none"], "forward")
  );
  const [session] = useState<TradeSessionFilter>("intraday");
  const [daysPreset, setDaysPreset] = useState<string>(() =>
    readEnumParam(initialQuery, "days", VALID_GRID_DAYS, "365")
  );
  const [startDate, setStartDate] = useState<string>(() => readDateParam(initialQuery, "start", ""));
  const [endDate, setEndDate] = useState<string>(() => readDateParam(initialQuery, "end", ""));
  const gridStrategies = useMemo(
    () => strategies.filter((s) => s.supports_grid !== false),
    [strategies]
  );

  const [strategyType, setStrategyType] = useState<string>(
    () => initialQuery.get("strategy")?.trim() || "vwap_reversion"
  );
  const [metric, setMetric] = useState<string>(() =>
    readEnumParam(initialQuery, "metric", Object.keys(OBJECTIVE_LABELS), "sharpe_ratio")
  );
  const [capital, setCapital] = useState<number>(100000);
  const [slippageBps, setSlippageBps] = useState<number>(2);
  const [autoSync, setAutoSync] = useState<boolean>(true);

  const activeStrategy = useMemo(
    () => gridStrategies.find((s) => s.type === strategyType) ?? gridStrategies[0],
    [gridStrategies, strategyType]
  );

  const [xParam, setXParam] = useState<string>("fast_period");
  const [yParam, setYParam] = useState<string>("slow_period");
  const [xValuesRaw, setXValuesRaw] = useState<string>("5, 7, 9, 12, 15, 18");
  const [yValuesRaw, setYValuesRaw] = useState<string>("15, 21, 26, 34, 45, 60");
  const [baseParams, setBaseParams] = useState<Record<string, number>>({});

  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<GridSearchResponse | null>(null);

  const handleRunGrid = async () => {
    if (!symbol || !xParam || xVals.length === 0) return;
    if (daysPreset === "custom" && !startDate) {
      toast.warning("自定义区间请先选择起始日期");
      return;
    }
    setLoading(true);
    try {
      const daysVal = daysPreset === "all" || daysPreset === "custom" ? null : Number(daysPreset);
      const res = await api.runGridSearch({
        symbol,
        period,
        strategy_type: strategyType,
        base_params: baseParams,
        x_param: xParam,
        x_values: xVals,
        y_param: yParam || null,
        y_values: yParam ? yVals : null,
        metric,
        start: daysPreset === "custom" && startDate ? startDate : null,
        end: daysPreset === "custom" && endDate ? endDate : null,
        days: daysVal,
        capital,
        slippage_bps: slippageBps,
        adjust,
        session,
        auto_sync: autoSync,
      });
      setResult(res);
      if (res.sync_info?.synced) {
        toast.success(
          `已自动同步 ${res.sync_info.fetched_bars.toLocaleString()} 根 K 线并完成网格寻优`,
          {
            description: `${res.sync_info.api_calls} 次 API · 已写入本地缓存`,
            duration: 5000,
          }
        );
        onDataChanged?.();
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  const xVals = useMemo(() => parseNumberList(xValuesRaw), [xValuesRaw]);
  const yVals = useMemo(() => (yParam ? parseNumberList(yValuesRaw) : []), [yParam, yValuesRaw]);
  const totalCombos = xVals.length * (yParam && yVals.length > 0 ? yVals.length : 1);

  useEffect(() => {
    if (!activeStrategy) return;
    const validNames = new Set(activeStrategy.params.map((p) => p.name));
    const pending = pendingAxisRef.current;
    pendingAxisRef.current = null;

    const p0 =
      pending?.x && validNames.has(pending.x)
        ? pending.x
        : (activeStrategy.params[0]?.name ?? "");
    const p1 =
      pending && pending.y !== undefined
        ? pending.y && validNames.has(pending.y) && pending.y !== p0
          ? pending.y
          : ""
        : (activeStrategy.params[1]?.name ?? "");
    setXParam(p0);
    setYParam(p1);
    setXValuesRaw(defaultAxisValues(activeStrategy.type, p0));
    setYValuesRaw(p1 ? defaultAxisValues(activeStrategy.type, p1) : "");
    const defs: Record<string, number> = {};
    for (const spec of activeStrategy.params) defs[spec.name] = spec.default;
    setBaseParams(defs);
  }, [activeStrategy?.type]);

  const defaultXParam = activeStrategy?.params[0]?.name ?? "";
  const defaultYParam = activeStrategy?.params[1]?.name ?? "";

  useTabQuerySync(
    "grid",
    active,
    {
      symbol: symbol.trim().toUpperCase() || undefined,
      period: period !== "1h" ? period : undefined,
      strategy: strategyType !== "vwap_reversion" ? strategyType : undefined,
      metric: metric !== "sharpe_ratio" ? metric : undefined,
      days: daysPreset !== "365" ? daysPreset : undefined,
      start: daysPreset === "custom" && startDate ? startDate : undefined,
      end: daysPreset === "custom" && endDate ? endDate : undefined,
      adjust: adjust !== "forward" ? adjust : undefined,
      x: xParam && xParam !== defaultXParam ? xParam : undefined,
      y: yParam !== defaultYParam ? (yParam || "none") : undefined,
    },
    (params) => {
      const nextSym = params.get("symbol")?.trim().toUpperCase();
      if (nextSym) setSymbol(nextSym);
      setPeriod(readEnumParam<Period>(params, "period", VALID_GRID_PERIODS, "1h"));
      const nextStrat = params.get("strategy")?.trim() || "vwap_reversion";
      const nextX = params.get("x")?.trim() || undefined;
      const rawY = params.get("y")?.trim();
      const nextY = rawY === "none" ? "" : rawY || undefined;
      if (nextX !== undefined || rawY !== undefined) {
        pendingAxisRef.current = { x: nextX, y: nextY };
      }
      setStrategyType(nextStrat);
      setMetric(readEnumParam(params, "metric", Object.keys(OBJECTIVE_LABELS), "sharpe_ratio"));
      const nextDays = readEnumParam(params, "days", VALID_GRID_DAYS, "365");
      setDaysPreset(nextDays);
      setStartDate(nextDays === "custom" ? readDateParam(params, "start", "") : "");
      setEndDate(nextDays === "custom" ? readDateParam(params, "end", "") : "");
      setAdjust(readEnumParam<AdjustMode>(params, "adjust", ["forward", "none"], "forward"));
    }
  );

  const jumpToWorkbench = (cell: GridCell) => {
    onLoadPreset({
      symbol: result?.symbol ?? symbol,
      period: (result?.period ?? period) as Period,
      strategyType: result?.strategy_type ?? strategyType,
      params: cell.params,
    });
  };

  return (
    <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
      {/* Left Grid Builder Panel */}
      <aside className="xl:col-span-4 rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-4">
        <div className="flex items-center justify-between border-b border-slate-800/80 pb-3">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-6 w-6 items-center justify-center rounded-md bg-amber-500/15 text-amber-300">
              <Grid3X3 className="w-3.5 h-3.5" />
            </span>
            <h2 className="text-sm font-semibold text-slate-100">参数网格寻优配置</h2>
          </div>
          <span
            className={`text-[11px] font-mono-num px-2 py-0.5 rounded-full border ${
              totalCombos > 200
                ? "bg-rose-500/15 text-rose-300 border-rose-500/30"
                : "bg-slate-800 text-cyan-300 border-slate-700"
            }`}
          >
            {totalCombos} / 200 组合
          </span>
        </div>

        <div className="space-y-3">
          <div>
            <label className="block text-[11px] text-slate-400 mb-1">标的与周期（支持按代码 / 名称搜索补全）</label>
            <div className="grid grid-cols-3 gap-2">
              <SymbolInput
                className="col-span-2"
                value={symbol}
                symbolName={currentSymbolName}
                onChange={setSymbol}
                onSelectItem={(item) => {
                  if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                  if (item.cached && item.cached_period) setPeriod(item.cached_period);
                }}
                onCatalogSynced={onDataChanged}
                placeholder="如 工业富联 / AMD / 700.HK"
              />
              <Select
                value={period}
                options={GRID_PERIOD_OPTIONS}
                onChange={setPeriod}
                buttonClassName="px-2.5 py-2 font-mono-num"
                ariaLabel="K 线周期"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <div className="flex items-center gap-1 mb-1">
                <label className="text-[11px] text-slate-400">策略模板</label>
                {activeStrategy && (
                  <HelpPopover
                    entry={getStrategyHelp(
                      activeStrategy.type,
                      activeStrategy.display_name,
                      activeStrategy.description
                    )}
                  />
                )}
              </div>
              <Select
                value={strategyType}
                options={gridStrategies.map((s) => ({
                  value: s.type,
                  label: s.display_name,
                  hint: s.category === "volume_price" ? "量价" : "经典",
                  help: getStrategyHelp(s.type, s.display_name, s.description),
                }))}
                onChange={setStrategyType}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="策略模板"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">优化目标</label>
              <Select
                value={metric}
                options={OBJECTIVE_OPTIONS}
                onChange={setMetric}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="优化目标"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">时间窗口</label>
              <Select
                value={daysPreset}
                options={GRID_DAYS_OPTIONS}
                onChange={setDaysPreset}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="时间窗口"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">复权方式</label>
              <Select
                value={adjust}
                options={GRID_ADJUST_OPTIONS}
                onChange={setAdjust}
                buttonClassName="px-2.5 py-1.5"
                ariaLabel="复权方式"
              />
            </div>
          </div>

          {daysPreset === "custom" && (
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">自定义起止区间</label>
              <DateRangePicker
                startDate={startDate}
                endDate={endDate}
                onChange={(s, e) => {
                  setStartDate(s);
                  setEndDate(e);
                }}
              />
            </div>
          )}

          {/* X Axis */}
          {activeStrategy && (
            <div className="rounded-lg border border-slate-800 bg-slate-900/50 p-3 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold text-cyan-300">X 轴扫描参数</span>
                <span className="text-[11px] text-slate-500 font-mono-num">{xVals.length} 个候选值</span>
              </div>
              <Select
                value={xParam}
                options={activeStrategy.params.map((spec) => ({
                  value: spec.name,
                  label: spec.label,
                  hint: spec.name,
                }))}
                onChange={(val) => {
                  setXParam(val);
                  setXValuesRaw(defaultAxisValues(activeStrategy.type, val));
                }}
                buttonClassName="px-2.5 py-1.5 bg-slate-950/80"
                ariaLabel="X 轴扫描参数"
              />
              <input
                value={xValuesRaw}
                onChange={(e) => setXValuesRaw(e.target.value)}
                placeholder="逗号分隔，例如 5, 7, 9, 12, 15"
                className="w-full rounded-md border border-slate-700/80 bg-slate-950/80 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num"
              />
            </div>
          )}

          {/* Y Axis */}
          {activeStrategy && (
            <div className="rounded-lg border border-slate-800 bg-slate-900/50 p-3 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold text-amber-300">Y 轴扫描参数（可选 2D 热力图）</span>
                <span className="text-[11px] text-slate-500 font-mono-num">{yParam ? `${yVals.length} 个` : "关闭"}</span>
              </div>
              <Select
                value={yParam}
                options={[
                  { value: "", label: "（无 — 仅一维扫描）" },
                  ...activeStrategy.params
                    .filter((p) => p.name !== xParam)
                    .map((spec) => ({
                      value: spec.name,
                      label: spec.label,
                      hint: spec.name,
                    })),
                ]}
                onChange={(val) => {
                  setYParam(val);
                  if (val) setYValuesRaw(defaultAxisValues(activeStrategy.type, val));
                }}
                buttonClassName="px-2.5 py-1.5 bg-slate-950/80"
                ariaLabel="Y 轴扫描参数"
              />
              {yParam && (
                <input
                  value={yValuesRaw}
                  onChange={(e) => setYValuesRaw(e.target.value)}
                  placeholder="逗号分隔，例如 15, 21, 26, 34, 45"
                  className="w-full rounded-md border border-slate-700/80 bg-slate-950/80 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num"
                />
              )}
            </div>
          )}

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">初始资金</label>
              <input
                type="number"
                value={capital}
                onChange={(e) => setCapital(Math.max(1000, Number(e.target.value) || 100000))}
                className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num"
              />
            </div>
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">双边滑点 (bps)</label>
              <input
                type="number"
                step={0.5}
                value={slippageBps}
                onChange={(e) => setSlippageBps(Math.max(0, Number(e.target.value) || 0))}
                className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num"
              />
            </div>
          </div>

          <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-800/80 bg-slate-900/50 px-3 py-2 cursor-pointer select-none">
            <span className="text-[11px] font-medium text-slate-200">缓存缺失时自动通过 HTTP 拉取</span>
            <input
              type="checkbox"
              checked={autoSync}
              onChange={(e) => setAutoSync(e.target.checked)}
              className="h-4 w-4 accent-cyan-400 rounded cursor-pointer"
            />
          </label>

          <button
            type="button"
            disabled={loading || totalCombos === 0 || totalCombos > 200}
            onClick={() => void handleRunGrid()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-amber-400 to-cyan-400 px-4 py-2.5 text-xs font-semibold text-slate-950 shadow-lg shadow-amber-500/15 hover:brightness-110 disabled:opacity-50 transition cursor-pointer"
          >
            {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Flame className="w-3.5 h-3.5" />}
            {loading ? "同步 / 网格计算中..." : "启动参数网格寻优"}
          </button>
        </div>
      </aside>

      {/* Right Visualization & Ranking Area */}
      <div className="xl:col-span-8 space-y-5 min-w-0">
        {result ? (
          <>
            {/* Best Parameter Highlight Card */}
            {result.best && (
              <div className="rounded-xl border border-cyan-500/30 bg-gradient-to-r from-cyan-500/10 via-[#0d1424] to-emerald-500/10 p-4 flex flex-wrap items-center justify-between gap-4">
                <div className="space-y-1">
                  <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-cyan-300">
                    <Sparkles className="w-3.5 h-3.5" />
                    最优参数组合（按 {OBJECTIVE_LABELS[result.metric] ?? result.metric}）
                  </div>
                  <div className="flex flex-wrap items-center gap-2 pt-0.5">
                    {Object.entries(result.best.params).map(([k, v]) => (
                      <span
                        key={k}
                        className="px-2 py-0.5 rounded-md bg-slate-900/90 border border-slate-700/80 text-xs font-mono-num text-slate-100"
                      >
                        {k}=<strong className="text-cyan-300">{v}</strong>
                      </span>
                    ))}
                  </div>
                  <div className="text-xs text-slate-400 font-mono-num pt-1">
                    收益{" "}
                    <strong className={result.best.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}>
                      {formatSignedPct(result.best.total_return_pct)}
                    </strong>{" "}
                    · 夏普 <strong className="text-cyan-300">{result.best.sharpe_ratio.toFixed(2)}</strong> · 最大回撤{" "}
                    <strong className="text-rose-400">-{result.best.max_drawdown_pct.toFixed(2)}%</strong> · 胜率{" "}
                    <strong className="text-slate-200">{result.best.win_rate_pct.toFixed(1)}%</strong> (
                    {result.best.closed_round_trips} 笔)
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => result.best && jumpToWorkbench(result.best)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-400/40 px-3.5 py-2 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 transition cursor-pointer"
                >
                  载入回测工作台复盘
                  <ArrowUpRight className="w-3.5 h-3.5" />
                </button>
              </div>
            )}

            {/* Heatmap / 1D Bar */}
            <GridHeatmapChart
              result={result}
              metricLabel={OBJECTIVE_LABELS[result.metric] ?? result.metric}
              onSelectCell={jumpToWorkbench}
              height={390}
            />

            {/* Ranked Table */}
            <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
              <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
                <h3 className="text-sm font-semibold text-slate-100">
                  参数组合排行榜（共 {result.cells.length} 组有效，跳过 {result.skipped_combinations} 组无效）
                </h3>
                <span className="text-[11px] text-slate-500 font-mono-num">
                  {result.symbol}
                  {getSymbolName(result.symbol) ? (
                    <span className="font-sans text-slate-400"> {getSymbolName(result.symbol)}</span>
                  ) : null}{" "}
                  · {result.period} · {result.bars_count.toLocaleString()} bars
                </span>
              </div>
              <div className="overflow-x-auto max-h-[380px]">
                <table className="w-full text-left text-xs">
                  <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                    <tr>
                      <th className="px-4 py-2.5">排名</th>
                      <th className="px-4 py-2.5">{result.x_param}</th>
                      {result.y_param && <th className="px-4 py-2.5">{result.y_param}</th>}
                      <th className="px-4 py-2.5 text-right">总收益</th>
                      <th className="px-4 py-2.5 text-right">夏普</th>
                      <th className="px-4 py-2.5 text-right">最大回撤</th>
                      <th className="px-4 py-2.5 text-right">胜率</th>
                      <th className="px-4 py-2.5 text-right">盈亏比</th>
                      <th className="px-4 py-2.5 text-right">回合数</th>
                      <th className="px-4 py-2.5 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono-num">
                    {result.cells.slice(0, 60).map((cell, idx) => (
                      <tr key={idx} className="hover:bg-slate-800/45 transition">
                        <td className="px-4 py-2.5 text-slate-500">#{idx + 1}</td>
                        <td className="px-4 py-2.5 text-cyan-300 font-semibold">{cell.x_value}</td>
                        {result.y_param && <td className="px-4 py-2.5 text-amber-300 font-semibold">{cell.y_value}</td>}
                        <td className={`px-4 py-2.5 text-right font-semibold ${cell.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                          {formatSignedPct(cell.total_return_pct)}
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-100">{cell.sharpe_ratio.toFixed(2)}</td>
                        <td className="px-4 py-2.5 text-right text-rose-400">-{cell.max_drawdown_pct.toFixed(2)}%</td>
                        <td className="px-4 py-2.5 text-right text-slate-300">{cell.win_rate_pct.toFixed(1)}%</td>
                        <td className="px-4 py-2.5 text-right text-slate-300">{cell.profit_factor.toFixed(2)}</td>
                        <td className="px-4 py-2.5 text-right text-slate-400">{cell.closed_round_trips}</td>
                        <td className="px-4 py-2.5 text-right font-sans">
                          <button
                            type="button"
                            onClick={() => jumpToWorkbench(cell)}
                            className="text-cyan-400 hover:text-cyan-300 font-medium cursor-pointer"
                          >
                            展开回测 →
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </>
        ) : (
          <div className="rounded-xl border border-dashed border-slate-800 bg-[#0d1424]/60 p-14 text-center space-y-2">
            <p className="text-sm font-medium text-slate-200">
              设置 X / Y 参数候选集合，点击「启动参数网格寻优」生成参数平原热力图
            </p>
            <p className="text-xs text-slate-500">
              自动过滤无效参数组合（如快线 ≥ 慢线、超卖 ≥ 超买），避免过拟合孤岛，点击热力图格子一键跳转 K 线复盘。
            </p>
          </div>
        )}
      </div>
    </div>
  );
}
