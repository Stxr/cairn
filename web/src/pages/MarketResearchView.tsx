import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  BarChart3,
  Check,
  CloudDownload,
  ExternalLink,
  LineChart,
  Loader2,
  Newspaper,
  RefreshCw,
  SlidersHorizontal,
} from "lucide-react";
import { KlineChart } from "../components/charts/KlineChart";
import { DateRangePicker } from "../components/ui/DatePicker";
import { HelpPopover } from "../components/ui/HelpPopover";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  formatSignedPct,
  marketBadgeStyle,
  safeExternalUrl,
} from "../lib/api";
import { COMMON_INDICATOR_OPTIONS, getIndicatorHelp } from "../lib/glossary";
import {
  getInitialTabParams,
  readDateParam,
  readEnumParam,
  useTabQuerySync,
} from "../lib/router";
import type {
  AdjustMode,
  BarPoint,
  BarsResponse,
  CacheItem,
  NewsContentItem,
  Period,
  TradeSessionFilter,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];

const PERIOD_OPTIONS: SelectOption<Period>[] = (
  ["1m", "5m", "15m", "30m", "1h", "day", "week", "month"] as Period[]
).map((p) => ({ value: p, label: p }));

const ADJUST_OPTIONS: SelectOption<AdjustMode>[] = [
  { value: "forward", label: "动态前复权" },
  { value: "none", label: "原始不复权" },
];

const DAYS_OPTIONS: SelectOption<string>[] = [
  { value: "all", label: "全部本地缓存" },
  { value: "7", label: "最近 7 天" },
  { value: "15", label: "最近 15 天" },
  { value: "30", label: "最近 30 天" },
  { value: "90", label: "最近 90 天" },
  { value: "365", label: "最近 1 年", hint: "365 天" },
  { value: "1095", label: "最近 3 年", hint: "1095 天" },
  { value: "2920", label: "最近 8 年", hint: "2920 天" },
  { value: "custom", label: "自定义区间" },
];

const SESSION_OPTIONS: SelectOption<TradeSessionFilter>[] = [
  { value: "intraday", label: "常规盘 (Intraday)" },
  { value: "all", label: "全时段 (含盘前盘后)" },
];

const DEFAULT_INDICES: { symbol: string; name: string }[] = [
  { symbol: ".DJI.US", name: "道琼斯指数" },
  { symbol: ".IXIC.US", name: "纳斯达克" },
  { symbol: ".SPX.US", name: "标普500" },
  { symbol: "HSI.HK", name: "恒生指数" },
  { symbol: "000001.SH", name: "上证指数" },
];

const VALID_PERIODS: readonly Period[] = ["1m", "5m", "15m", "30m", "1h", "day", "week", "month"];
const VALID_DAYS = ["all", "7", "15", "30", "90", "365", "1095", "2920", "custom"] as const;
const DEFAULT_RESEARCH_INDICATORS = ["ma", "vol", "macd"];
const VALID_INDICATOR_IDS = new Set(COMMON_INDICATOR_OPTIONS.map((o) => o.id));

function parseIndicatorParam(raw: string | null): string[] {
  if (!raw) return [...DEFAULT_RESEARCH_INDICATORS];
  const parsed = raw
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter((id) => VALID_INDICATOR_IDS.has(id));
  return parsed.length > 0 ? Array.from(new Set(parsed)) : [...DEFAULT_RESEARCH_INDICATORS];
}

function indicatorsDifferFromDefault(list: string[]): boolean {
  if (list.length !== DEFAULT_RESEARCH_INDICATORS.length) return true;
  const sortedA = [...list].sort().join(",");
  const sortedB = [...DEFAULT_RESEARCH_INDICATORS].sort().join(",");
  return sortedA !== sortedB;
}

interface MarketResearchViewProps {
  active?: boolean;
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  onJumpBacktest: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

export function MarketResearchView({
  active = true,
  cacheItems,
  universeSymbols,
  symbolNames,
  onJumpBacktest,
  onResolveSymbolName,
  onDataChanged,
}: MarketResearchViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("research"), []);
  const urlSymbolInit = initialQuery.get("symbol")?.trim().toUpperCase() || "";

  const [symbol, setSymbol] = useState<string>(
    () => urlSymbolInit || cacheItems[0]?.symbol || universeSymbols[0]?.symbol || ".DJI.US"
  );
  const [period, setPeriod] = useState<Period>(() =>
    readEnumParam<Period>(initialQuery, "period", VALID_PERIODS, "1h")
  );
  const [adjust, setAdjust] = useState<AdjustMode>(() =>
    readEnumParam<AdjustMode>(initialQuery, "adjust", ["forward", "none"], "forward")
  );
  const [session, setSession] = useState<TradeSessionFilter>(() =>
    readEnumParam<TradeSessionFilter>(initialQuery, "session", ["intraday", "all"], "intraday")
  );
  const [daysPreset, setDaysPreset] = useState<string>(() =>
    readEnumParam(initialQuery, "days", VALID_DAYS, "365")
  );
  const [startDate, setStartDate] = useState<string>(() => readDateParam(initialQuery, "start", ""));
  const [endDate, setEndDate] = useState<string>(() => readDateParam(initialQuery, "end", ""));
  const [autoSync, setAutoSync] = useState<boolean>(true);
  const [selectedIndicators, setSelectedIndicators] = useState<string[]>(() =>
    parseIndicatorParam(initialQuery.get("ind"))
  );

  const [barsResp, setBarsResp] = useState<BarsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [newsOpen, setNewsOpen] = useState(false);
  const [newsItems, setNewsItems] = useState<NewsContentItem[]>([]);
  const [newsFor, setNewsFor] = useState<string>("");
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsError, setNewsError] = useState<string | null>(null);

  const seqRef = useRef(0);
  const initPickedRef = useRef(Boolean(urlSymbolInit));

  useTabQuerySync(
    "research",
    active,
    {
      symbol: symbol.trim().toUpperCase() || undefined,
      period: period !== "1h" ? period : undefined,
      days: daysPreset !== "365" ? daysPreset : undefined,
      start: daysPreset === "custom" && startDate ? startDate : undefined,
      end: daysPreset === "custom" && endDate ? endDate : undefined,
      adjust: adjust !== "forward" ? adjust : undefined,
      session: session !== "intraday" ? session : undefined,
      ind: indicatorsDifferFromDefault(selectedIndicators)
        ? selectedIndicators.join(",")
        : undefined,
    },
    (params) => {
      const nextSym = params.get("symbol")?.trim().toUpperCase();
      if (nextSym) {
        initPickedRef.current = true;
        setSymbol(nextSym);
      }
      setPeriod(readEnumParam<Period>(params, "period", VALID_PERIODS, "1h"));
      setAdjust(readEnumParam<AdjustMode>(params, "adjust", ["forward", "none"], "forward"));
      setSession(readEnumParam<TradeSessionFilter>(params, "session", ["intraday", "all"], "intraday"));
      const nextDays = readEnumParam(params, "days", VALID_DAYS, "365");
      setDaysPreset(nextDays);
      setStartDate(nextDays === "custom" ? readDateParam(params, "start", "") : "");
      setEndDate(nextDays === "custom" ? readDateParam(params, "end", "") : "");
      if (params.has("ind")) {
        setSelectedIndicators(parseIndicatorParam(params.get("ind")));
      }
    }
  );

  const mainIndOptions = useMemo(
    () => COMMON_INDICATOR_OPTIONS.filter((o) => o.pane === "main"),
    []
  );
  const subIndOptions = useMemo(
    () => COMMON_INDICATOR_OPTIONS.filter((o) => o.pane === "sub"),
    []
  );

  const quickChoices = useMemo(() => {
    const map = new Map<string, { symbol: string; name: string; period?: Period; cached: boolean }>();
    for (const c of cacheItems) {
      const key = c.symbol.toUpperCase();
      if (!map.has(key) || c.period === period) {
        map.set(key, {
          symbol: key,
          name: c.name || symbolNames?.[key] || "",
          period: c.period,
          cached: true,
        });
      }
    }
    for (const idx of DEFAULT_INDICES) {
      if (!map.has(idx.symbol)) {
        map.set(idx.symbol, { symbol: idx.symbol, name: idx.name, cached: false });
      }
    }
    for (const u of universeSymbols) {
      const key = u.symbol.toUpperCase();
      if (!map.has(key)) {
        map.set(key, { symbol: key, name: u.name || symbolNames?.[key] || "", cached: false });
      }
    }
    return Array.from(map.values()).slice(0, 12);
  }, [cacheItems, universeSymbols, symbolNames, period]);

  const loadBars = useCallback(
    async (override?: { symbol?: string; period?: Period }) => {
      const targetSym = (override?.symbol ?? symbol).trim().toUpperCase();
      const targetPeriod = override?.period ?? period;
      if (!targetSym) return;
      if (daysPreset === "custom" && !startDate) return;

      const seq = ++seqRef.current;
      setLoading(true);
      setError(null);
      try {
        const daysVal =
          daysPreset === "all" || daysPreset === "custom" ? undefined : Number(daysPreset);
        const res = await api.getBars({
          symbol: targetSym,
          period: targetPeriod,
          session,
          adjust,
          start: daysPreset === "custom" && startDate ? startDate : undefined,
          end: daysPreset === "custom" && endDate ? endDate : undefined,
          days: daysVal,
          limit: 12000,
          indicators: selectedIndicators,
          autoSync,
        });
        if (seqRef.current !== seq) return;
        setBarsResp(res);
        if (res.sync_info?.synced) {
          onDataChanged?.();
        }
      } catch (err) {
        if (seqRef.current !== seq) return;
        setBarsResp(null);
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (seqRef.current === seq) setLoading(false);
      }
    },
    [
      symbol,
      period,
      session,
      adjust,
      daysPreset,
      startDate,
      endDate,
      selectedIndicators,
      autoSync,
      onDataChanged,
    ]
  );

  // Sync first cached item symbol once bootstrap finishes if no URL symbol was provided (keep default 1h period)
  useEffect(() => {
    if (!initPickedRef.current && cacheItems.length > 0) {
      initPickedRef.current = true;
      const first = cacheItems.find((c) => c.period === "1h") ?? cacheItems[0];
      setSymbol(first.symbol);
    }
  }, [cacheItems]);

  // Reload whenever query inputs or indicator toggles change
  useEffect(() => {
    void loadBars();
  }, [loadBars]);

  const toggleIndicator = (id: string) => {
    setSelectedIndicators((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  };

  const loadNews = async () => {
    const sym = symbol.trim().toUpperCase();
    if (!sym) return;
    setNewsOpen(true);
    setNewsLoading(true);
    setNewsError(null);
    try {
      const res = await api.getNews({
        symbol: sym,
        limit: 15,
        include_topics: false,
        include_temps: false,
      });
      setNewsItems(res.news);
      setNewsFor(sym);
    } catch (err) {
      setNewsError(err instanceof Error ? err.message : String(err));
    } finally {
      setNewsLoading(false);
    }
  };

  const bars = barsResp?.bars ?? EMPTY_BARS;
  const stats = useMemo(() => {
    if (bars.length === 0) return null;
    const first = bars[0];
    const last = bars[bars.length - 1];
    let hi = -Infinity;
    let lo = Infinity;
    let totalVol = 0;
    for (const b of bars) {
      if (b.high > hi) hi = b.high;
      if (b.low < lo) lo = b.low;
      totalVol += b.volume;
    }
    const chgPct = first.open > 0 ? ((last.close - first.open) / first.open) * 100 : 0;
    const ampPct = lo > 0 ? ((hi - lo) / lo) * 100 : 0;
    return {
      latestClose: last.close,
      chgPct,
      hi,
      lo,
      ampPct,
      avgVol: Math.round(totalVol / bars.length),
      earliest: first.timestamp,
      latest: last.timestamp,
    };
  }, [bars]);

  const currentName =
    symbolNames?.[symbol.trim().toUpperCase()] ??
    DEFAULT_INDICES.find((i) => i.symbol === symbol.trim().toUpperCase())?.name ??
    "";

  const showVolumePane = selectedIndicators.includes("vol");

  return (
    <div className="space-y-4">
      {/* Top Research Control Bar */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <LineChart className="w-4 h-4 text-cyan-400" />
            <h2 className="text-sm font-semibold text-slate-100">大盘与个股历史行情研究</h2>
            <span className="text-[11px] text-slate-500 hidden sm:inline">
              纯看盘复盘 · 自由叠加常用技术指标（无策略买卖点干扰）
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void loadBars()}
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2.5 py-1.5 text-xs text-slate-300 hover:text-slate-100 hover:border-slate-600 transition cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin text-cyan-400" : ""}`} />
              刷新图表
            </button>
            <button
              type="button"
              onClick={() => onJumpBacktest({ symbol: symbol.trim().toUpperCase(), period })}
              className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/25 transition cursor-pointer"
            >
              带入单标的回测
              <ArrowUpRight className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {/* Query Inputs Grid */}
        <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-end">
          <div className="md:col-span-4">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">
              大盘指数 / 个股标的
            </label>
            <SymbolInput
              value={symbol}
              symbolName={currentName}
              onChange={setSymbol}
              onSelectItem={(item) => {
                if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                if (item.cached && item.cached_period) setPeriod(item.cached_period);
              }}
              onCatalogSynced={onDataChanged}
              placeholder="输入代码或名称，如 道琼斯 / 纳斯达克 / 腾讯 / 茅台"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">K 线周期</label>
            <Select
              value={period}
              options={PERIOD_OPTIONS}
              onChange={setPeriod}
              buttonClassName="px-2.5 py-2 font-mono-num"
              ariaLabel="K 线周期"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">时间窗口</label>
            <Select
              value={daysPreset}
              options={DAYS_OPTIONS}
              onChange={setDaysPreset}
              buttonClassName="px-2.5 py-2"
              ariaLabel="时间窗口"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">复权口径</label>
            <Select
              value={adjust}
              options={ADJUST_OPTIONS}
              onChange={setAdjust}
              buttonClassName="px-2.5 py-2"
              ariaLabel="复权口径"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">交易时段</label>
            <Select
              value={session}
              options={SESSION_OPTIONS}
              onChange={setSession}
              buttonClassName="px-2.5 py-2"
              ariaLabel="交易时段"
            />
          </div>
        </div>

        {daysPreset === "custom" && (
          <div className="flex flex-wrap items-center gap-3 rounded-lg border border-slate-800 bg-slate-900/50 px-3 py-2 text-xs">
            <span className="text-[11px] font-medium text-slate-400">自定义研究区间</span>
            <DateRangePicker
              className="w-64"
              startDate={startDate}
              endDate={endDate}
              onChange={(s, e) => {
                setStartDate(s);
                setEndDate(e);
              }}
            />
          </div>
        )}

        {/* Quick Symbol Chips + Auto-Sync Toggle */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-slate-500 mr-0.5">快捷切换：</span>
            {quickChoices.map((item) => {
              const active = symbol.trim().toUpperCase() === item.symbol;
              return (
                <button
                  key={item.symbol}
                  type="button"
                  onClick={() => {
                    setSymbol(item.symbol);
                    if (item.period) setPeriod(item.period);
                  }}
                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-mono-num border transition cursor-pointer ${
                    active
                      ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/45"
                      : "bg-slate-900/70 text-slate-300 border-slate-800 hover:border-slate-700 hover:text-slate-100"
                  }`}
                >
                  <span>{item.symbol}</span>
                  {item.name && (
                    <span className={`font-sans ${active ? "text-cyan-300/85" : "text-slate-500"}`}>
                      {item.name}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          <label className="inline-flex items-center gap-2 text-[11px] text-slate-400 cursor-pointer select-none shrink-0">
            <input
              type="checkbox"
              checked={autoSync}
              onChange={(e) => setAutoSync(e.target.checked)}
              className="h-3.5 w-3.5 accent-cyan-400 rounded cursor-pointer"
            />
            <span>缓存缺失自动拉取</span>
          </label>
        </div>
      </div>

      {/* Common Technical Indicator Selector Ribbon (each pill has `?` beginner help!) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-4 py-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs">
            <SlidersHorizontal className="w-3.5 h-3.5 text-cyan-400" />
            <span className="font-semibold text-slate-200">常用技术指标叠加</span>
            <span className="text-[11px] text-slate-500">
              点击指标名自由开关，点击旁边 <strong className="text-cyan-400">?</strong> 查看新手白话解读
            </span>
          </div>
          <div className="flex items-center gap-2 text-[11px]">
            <button
              type="button"
              onClick={() => setSelectedIndicators(["ma", "vol", "macd"])}
              className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
            >
              经典默认
            </button>
            <span className="text-slate-700">·</span>
            <button
              type="button"
              onClick={() => setSelectedIndicators(["ma", "boll", "vol", "macd", "rsi"])}
              className="text-emerald-400 hover:text-emerald-300 cursor-pointer"
            >
              全能看盘
            </button>
            <span className="text-slate-700">·</span>
            <button
              type="button"
              onClick={() => setSelectedIndicators(["vol"])}
              className="text-slate-400 hover:text-slate-200 cursor-pointer"
            >
              仅裸 K + 成交量
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-y-2 gap-x-4">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[10px] uppercase tracking-wider text-slate-500 font-semibold mr-1">
              主图叠加
            </span>
            {mainIndOptions.map((opt) => {
              const active = selectedIndicators.includes(opt.id);
              return (
                <div
                  key={opt.id}
                  className={`inline-flex items-center gap-1 rounded-lg border pl-2.5 pr-1.5 py-1 text-[11px] transition ${
                    active
                      ? "bg-cyan-500/15 text-cyan-200 border-cyan-500/40"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:border-slate-700 hover:text-slate-200"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => toggleIndicator(opt.id)}
                    className="inline-flex items-center gap-1.5 cursor-pointer"
                  >
                    <span
                      className={`inline-flex h-3.5 w-3.5 items-center justify-center rounded border ${
                        active
                          ? "bg-cyan-400/25 border-cyan-400 text-cyan-200"
                          : "border-slate-700"
                      }`}
                    >
                      {active && <Check className="w-2.5 h-2.5" />}
                    </span>
                    <span className="font-medium">{opt.label}</span>
                    <span className="text-[10px] text-slate-500 hidden sm:inline">{opt.shortDesc}</span>
                  </button>
                  <HelpPopover entry={getIndicatorHelp(opt.id)} />
                </div>
              );
            })}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[10px] uppercase tracking-wider text-slate-500 font-semibold mr-1">
              独立副图
            </span>
            {subIndOptions.map((opt) => {
              const active = selectedIndicators.includes(opt.id);
              return (
                <div
                  key={opt.id}
                  className={`inline-flex items-center gap-1 rounded-lg border pl-2.5 pr-1.5 py-1 text-[11px] transition ${
                    active
                      ? "bg-violet-500/15 text-violet-200 border-violet-500/40"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:border-slate-700 hover:text-slate-200"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => toggleIndicator(opt.id)}
                    className="inline-flex items-center gap-1.5 cursor-pointer"
                  >
                    <span
                      className={`inline-flex h-3.5 w-3.5 items-center justify-center rounded border ${
                        active
                          ? "bg-violet-400/25 border-violet-400 text-violet-200"
                          : "border-slate-700"
                      }`}
                    >
                      {active && <Check className="w-2.5 h-2.5" />}
                    </span>
                    <span className="font-medium">{opt.label}</span>
                    <span className="text-[10px] text-slate-500 hidden sm:inline">{opt.shortDesc}</span>
                  </button>
                  <HelpPopover entry={getIndicatorHelp(opt.id)} />
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Sync Notice / Error */}
      {barsResp?.sync_info?.synced && (
        <div className="flex items-start gap-2.5 rounded-xl border border-emerald-500/35 bg-emerald-500/10 px-4 py-2.5 text-xs text-emerald-200">
          <CloudDownload className="w-4 h-4 text-emerald-400 shrink-0 mt-0.5" />
          <span>
            已自动从 Longbridge HTTP 通道同步{" "}
            <strong className="font-mono-num">{barsResp.sync_info.fetched_bars.toLocaleString()}</strong> 根 K 线
            并写入本地缓存，后续查看零 API 请求。
          </span>
        </div>
      )}

      {error && (
        <div className="flex items-start gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
          <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
          <span>{error}</span>
        </div>
      )}

      {/* Compact Market Stats Strip */}
      {stats && barsResp && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-3.5 py-2.5">
            <div className="flex items-center justify-between text-[11px] text-slate-400">
              <span>最新收盘 · 区间涨跌</span>
              <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(barsResp.market)}`}>
                {barsResp.market}
              </span>
            </div>
            <div className="mt-1 flex items-baseline gap-2 font-mono-num">
              <span className="text-lg font-semibold text-slate-100">{stats.latestClose.toFixed(3)}</span>
              <span className={`text-xs font-semibold ${stats.chgPct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                {formatSignedPct(stats.chgPct)}
              </span>
            </div>
          </div>

          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-400">区间最高 / 最低（振幅）</div>
            <div className="mt-1 font-mono-num text-sm font-semibold text-slate-200">
              <span className="text-emerald-400">{stats.hi.toFixed(2)}</span>
              <span className="text-slate-600 mx-1.5">/</span>
              <span className="text-rose-400">{stats.lo.toFixed(2)}</span>
              <span className="ml-2 text-xs text-slate-400">({stats.ampPct.toFixed(1)}%)</span>
            </div>
          </div>

          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-3.5 py-2.5">
            <div className="flex items-center gap-1 text-[11px] text-slate-400">
              <BarChart3 className="w-3 h-3 text-cyan-400" />
              <span>均根成交量</span>
            </div>
            <div className="mt-1 font-mono-num text-base font-semibold text-slate-100">
              {stats.avgVol.toLocaleString()} <span className="text-[11px] text-slate-500 font-sans">股/根</span>
            </div>
          </div>

          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-400">已加载 K 线 ({barsResp.count.toLocaleString()} 根)</div>
            <div className="mt-1 font-mono-num text-[11px] text-slate-300 truncate">
              {formatIsoShort(stats.earliest, barsResp.timezone)} → {formatIsoShort(stats.latest, barsResp.timezone)}
            </div>
          </div>
        </div>
      )}

      {/* Main Multi-Pane Research Chart */}
      {loading && bars.length === 0 ? (
        <div className="rounded-xl border border-slate-800/80 bg-[#0b1120] h-[460px] flex items-center justify-center gap-2 text-xs text-slate-400">
          <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
          正在加载 {symbol} ({period}) 历史行情并计算技术指标...
        </div>
      ) : (
        <KlineChart
          symbol={barsResp?.symbol ?? symbol.trim().toUpperCase()}
          symbolName={currentName}
          period={barsResp?.period ?? period}
          timezone={barsResp?.timezone}
          bars={bars}
          indicators={barsResp?.indicators}
          showVolume={showVolumePane}
          height={440}
        />
      )}

      {/* Optional On-Demand Symbol News Drawer */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
        <div className="flex items-center justify-between px-4 py-2.5 bg-slate-900/40">
          <div className="flex items-center gap-2 text-xs font-medium text-slate-200">
            <Newspaper className="w-3.5 h-3.5 text-cyan-400" />
            <span>{symbol.trim().toUpperCase()} 长桥关联资讯</span>
            {newsFor === symbol.trim().toUpperCase() && newsItems.length > 0 && (
              <span className="text-[11px] text-slate-500">({newsItems.length} 条)</span>
            )}
          </div>
          <button
            type="button"
            onClick={() => {
              if (newsOpen && newsFor === symbol.trim().toUpperCase()) {
                setNewsOpen(false);
              } else {
                void loadNews();
              }
            }}
            className="text-xs text-cyan-400 hover:text-cyan-300 cursor-pointer"
          >
            {newsLoading
              ? "加载中..."
              : newsOpen && newsFor === symbol.trim().toUpperCase()
              ? "收起资讯"
              : "拉取该标的最新资讯"}
          </button>
        </div>

        {newsOpen && (
          <div className="border-t border-slate-800/70 divide-y divide-slate-800/60 max-h-[300px] overflow-y-auto">
            {newsLoading ? (
              <div className="py-8 flex items-center justify-center gap-2 text-xs text-slate-400">
                <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                正在获取长桥实时资讯...
              </div>
            ) : newsError ? (
              <div className="p-4 text-xs text-rose-300">{newsError}</div>
            ) : newsItems.length === 0 ? (
              <div className="py-8 text-center text-xs text-slate-500">暂无该标的相关资讯</div>
            ) : (
              newsItems.map((item) => {
                const href = safeExternalUrl(item.url);
                const headline = cleanLongbridgeText(item.title) || cleanLongbridgeText(item.description);
                const body = item.title ? cleanLongbridgeText(item.description) : "";
                const inner = (
                  <>
                    <div className="flex items-start justify-between gap-3">
                      <span className="text-xs font-medium text-slate-100 group-hover:text-cyan-300 inline-flex items-center gap-1.5">
                        <span>{headline}</span>
                        {href && <ExternalLink className="w-3 h-3 text-slate-500 shrink-0" />}
                      </span>
                      <span className="text-[11px] font-mono-num text-slate-500 shrink-0">
                        {formatIsoShort(item.published_at, barsResp?.timezone)}
                      </span>
                    </div>
                    {body && <p className="text-[11px] text-slate-400 line-clamp-2">{body}</p>}
                  </>
                );
                return href ? (
                  <a
                    key={item.id}
                    href={href}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="group block px-4 py-2.5 hover:bg-slate-800/45 transition space-y-1 no-underline"
                  >
                    {inner}
                  </a>
                ) : (
                  <div key={item.id} className="px-4 py-2.5 space-y-1">
                    {inner}
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>
    </div>
  );
}
