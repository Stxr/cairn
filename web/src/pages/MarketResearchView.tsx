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
import { HelpPopover } from "../components/ui/HelpPopover";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import {
  CustomDateRangeRow,
  TimeWindowSelect,
  resolveTimeWindowQuery,
} from "../components/ui/TimeWindowControls";
import { toast } from "../components/ui/Toast";
import { usePersistedRecord } from "../hooks/usePersistedState";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  formatSignedPct,
  marketBadgeStyle,
  safeExternalUrl,
} from "../lib/api";
import {
  BACKTEST_ADJUST_OPTIONS,
  BACKTEST_PERIOD_OPTIONS,
  BACKTEST_SESSION_OPTIONS,
  buildBacktestDaysOptions,
} from "../lib/backtestPrefs";
import { isValidIsoDate } from "../lib/date";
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

const RESEARCH_PREFS_STORAGE_KEY = "cairn.research.prefs.v2";
const DEFAULT_RESEARCH_SYMBOL = "399006.SZ";

const DAYS_OPTIONS: SelectOption<string>[] = buildBacktestDaysOptions("全部本地缓存");

const DEFAULT_INDICES: { symbol: string; name: string }[] = [
  { symbol: "399006.SZ", name: "创业板指" },
  { symbol: "000001.SH", name: "上证指数" },
  { symbol: "000300.SH", name: "沪深300" },
  { symbol: "HSI.HK", name: "恒生指数" },
  { symbol: ".IXIC.US", name: "纳斯达克" },
  { symbol: ".SPX.US", name: "标普500" },
  { symbol: ".DJI.US", name: "道琼斯指数" },
];

interface ResearchPrefs {
  symbol: string;
  period: Period;
  daysPreset: string;
  startDate: string;
  endDate: string;
  adjust: AdjustMode;
  session: TradeSessionFilter;
  autoSync: boolean;
  selectedIndicators: string[];
}

const DEFAULT_RESEARCH_INDICATORS = ["ma", "vol", "macd"];

const DEFAULT_RESEARCH_PREFS: ResearchPrefs = {
  symbol: DEFAULT_RESEARCH_SYMBOL,
  period: "day",
  daysPreset: "365",
  startDate: "",
  endDate: "",
  adjust: "forward",
  session: "intraday",
  autoSync: true,
  selectedIndicators: DEFAULT_RESEARCH_INDICATORS,
};

const VALID_PERIOD_LIST: readonly Period[] = BACKTEST_PERIOD_OPTIONS.map((o) => o.value);
const VALID_DAYS_LIST: readonly string[] = DAYS_OPTIONS.map((o) => o.value);
const VALID_PERIODS = new Set<Period>(VALID_PERIOD_LIST);
const VALID_ADJUSTS = new Set<AdjustMode>(BACKTEST_ADJUST_OPTIONS.map((o) => o.value));
const VALID_SESSIONS = new Set<TradeSessionFilter>(BACKTEST_SESSION_OPTIONS.map((o) => o.value));
const VALID_DAYS_PRESETS = new Set<string>(VALID_DAYS_LIST);
const VALID_INDICATORS = new Set<string>(COMMON_INDICATOR_OPTIONS.map((o) => o.id));

function sanitizeResearchPrefs(raw: unknown): Partial<ResearchPrefs> {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: Partial<ResearchPrefs> = {};

  if (typeof obj.symbol === "string") {
    const cleanSym = obj.symbol.trim().toUpperCase();
    if (cleanSym && cleanSym.length <= 32) {
      out.symbol = cleanSym;
    }
  }
  if (typeof obj.period === "string" && VALID_PERIODS.has(obj.period as Period)) {
    out.period = obj.period as Period;
  }
  if (typeof obj.daysPreset === "string" && VALID_DAYS_PRESETS.has(obj.daysPreset)) {
    out.daysPreset = obj.daysPreset;
  }
  if (obj.startDate === "" || isValidIsoDate(obj.startDate)) {
    out.startDate = obj.startDate;
  }
  if (obj.endDate === "" || isValidIsoDate(obj.endDate)) {
    out.endDate = obj.endDate;
  }
  if (typeof obj.adjust === "string" && VALID_ADJUSTS.has(obj.adjust as AdjustMode)) {
    out.adjust = obj.adjust as AdjustMode;
  }
  if (typeof obj.session === "string" && VALID_SESSIONS.has(obj.session as TradeSessionFilter)) {
    out.session = obj.session as TradeSessionFilter;
  }
  if (typeof obj.autoSync === "boolean") {
    out.autoSync = obj.autoSync;
  }
  if (Array.isArray(obj.selectedIndicators)) {
    out.selectedIndicators = Array.from(
      new Set(
        obj.selectedIndicators.filter(
          (id): id is string => typeof id === "string" && VALID_INDICATORS.has(id)
        )
      )
    );
  }

  return out;
}

function parseIndicatorParam(raw: string | null): string[] {
  if (!raw) return [...DEFAULT_RESEARCH_INDICATORS];
  const parsed = raw
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter((id) => VALID_INDICATORS.has(id));
  return parsed.length > 0 ? Array.from(new Set(parsed)) : [...DEFAULT_RESEARCH_INDICATORS];
}

function indicatorsDifferFromDefault(list: string[]): boolean {
  if (list.length !== DEFAULT_RESEARCH_INDICATORS.length) return true;
  const sortedA = [...list].sort().join(",");
  const sortedB = [...DEFAULT_RESEARCH_INDICATORS].sort().join(",");
  return sortedA !== sortedB;
}

function extractResearchPrefsFromQuery(params: URLSearchParams): Partial<ResearchPrefs> {
  const patch: Partial<ResearchPrefs> = {};
  const urlSym = params.get("symbol")?.trim().toUpperCase();
  if (urlSym) {
    patch.symbol = urlSym;
  }
  if (params.has("period")) {
    patch.period = readEnumParam<Period>(params, "period", VALID_PERIOD_LIST, "day");
  }
  if (params.has("days")) {
    const nextDays = readEnumParam(params, "days", VALID_DAYS_LIST, "365");
    patch.daysPreset = nextDays;
    if (nextDays === "custom") {
      patch.startDate = readDateParam(params, "start", "");
      patch.endDate = readDateParam(params, "end", "");
    }
  } else {
    if (params.has("start")) patch.startDate = readDateParam(params, "start", "");
    if (params.has("end")) patch.endDate = readDateParam(params, "end", "");
  }
  if (params.has("adjust")) {
    patch.adjust = readEnumParam<AdjustMode>(params, "adjust", ["forward", "none"], "forward");
  }
  if (params.has("session")) {
    patch.session = readEnumParam<TradeSessionFilter>(params, "session", ["intraday", "all"], "intraday");
  }
  if (params.has("ind")) {
    patch.selectedIndicators = parseIndicatorParam(params.get("ind"));
  }
  return patch;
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

  const { prefs: storedPrefs, updatePrefs: savePrefs } = usePersistedRecord<ResearchPrefs>(
    RESEARCH_PREFS_STORAGE_KEY,
    DEFAULT_RESEARCH_PREFS,
    sanitizeResearchPrefs
  );
  const [urlOverride, setUrlOverride] = useState<Partial<ResearchPrefs>>(() =>
    extractResearchPrefsFromQuery(initialQuery)
  );

  const effectivePrefs = useMemo<ResearchPrefs>(
    () => ({ ...storedPrefs, ...urlOverride }),
    [storedPrefs, urlOverride]
  );
  const {
    symbol,
    period,
    daysPreset,
    startDate,
    endDate,
    adjust,
    session,
    autoSync,
    selectedIndicators,
  } = effectivePrefs;

  const updatePrefs = useCallback(
    (patch: Partial<ResearchPrefs>) => {
      savePrefs(patch);
      setUrlOverride((prev) => {
        const keys = Object.keys(patch) as (keyof ResearchPrefs)[];
        if (keys.every((k) => prev[k] === undefined)) return prev;
        const next = { ...prev };
        for (const k of keys) delete next[k];
        return next;
      });
    },
    [savePrefs]
  );

  const setSymbol = useCallback(
    (next: string) => {
      const clean = next.trim().toUpperCase();
      if (clean) updatePrefs({ symbol: clean });
    },
    [updatePrefs]
  );

  const [barsResp, setBarsResp] = useState<BarsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [syncingLatest, setSyncingLatest] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [newsOpen, setNewsOpen] = useState(false);
  const [newsItems, setNewsItems] = useState<NewsContentItem[]>([]);
  const [newsFor, setNewsFor] = useState<string>("");
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsError, setNewsError] = useState<string | null>(null);

  const seqRef = useRef(0);
  const initialRefreshDoneRef = useRef(false);

  const normalizedSymbol = symbol.trim().toUpperCase();
  useTabQuerySync(
    "research",
    active,
    {
      symbol:
        normalizedSymbol && normalizedSymbol !== DEFAULT_RESEARCH_SYMBOL
          ? normalizedSymbol
          : undefined,
      period: period !== "day" ? period : undefined,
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
      setUrlOverride(extractResearchPrefsFromQuery(params));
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
    const map = new Map<string, { symbol: string; name: string; cached: boolean }>();
    const defaultIdx = DEFAULT_INDICES[0];
    map.set(defaultIdx.symbol, {
      symbol: defaultIdx.symbol,
      name: symbolNames?.[defaultIdx.symbol] || defaultIdx.name,
      cached: cacheItems.some((c) => c.symbol.toUpperCase() === defaultIdx.symbol),
    });
    for (const c of cacheItems) {
      const key = c.symbol.toUpperCase();
      if (!map.has(key)) {
        map.set(key, {
          symbol: key,
          name: c.name || symbolNames?.[key] || "",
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
  }, [cacheItems, universeSymbols, symbolNames]);

  const loadBars = useCallback(
    async (override?: {
      symbol?: string;
      period?: Period;
      refreshLatest?: boolean;
      manualRefresh?: boolean;
    }) => {
      const targetSym = (override?.symbol ?? symbol).trim().toUpperCase();
      const targetPeriod = override?.period ?? period;
      if (!targetSym) return;
      const windowQuery = resolveTimeWindowQuery(daysPreset, startDate, endDate);
      if (!windowQuery.valid) return;

      let shouldRefresh = Boolean(override?.refreshLatest);
      if (!initialRefreshDoneRef.current) {
        initialRefreshDoneRef.current = true;
        shouldRefresh = override?.refreshLatest ?? true;
      }

      const seq = ++seqRef.current;
      setLoading(true);
      if (shouldRefresh) setSyncingLatest(true);
      setError(null);
      try {
        const res = await api.getBars({
          symbol: targetSym,
          period: targetPeriod,
          session,
          adjust,
          start: windowQuery.start ?? undefined,
          end: windowQuery.end ?? undefined,
          days: windowQuery.days ?? undefined,
          limit: 12000,
          indicators: selectedIndicators,
          autoSync,
          refreshLatest: shouldRefresh,
        });
        if (seqRef.current !== seq) return;
        setBarsResp(res);
        if (res.sync_info?.synced && res.sync_info.fetched_bars > 0) {
          toast.success(`已同步最新 ${res.sync_info.fetched_bars.toLocaleString()} 根 K 线`, {
            description: `${res.sync_info.api_calls} 次 API，已写入本地缓存`,
          });
          onDataChanged?.();
        } else if (override?.manualRefresh) {
          const note = res.sync_info?.note ?? "";
          if (note.includes("失败") || note.includes("未同步") || note.includes("配额")) {
            toast.warning(note);
          } else {
            toast.info("本地已是最新 K 线，无需额外拉取");
          }
        }
      } catch (err) {
        if (seqRef.current !== seq) return;
        setBarsResp(null);
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (seqRef.current === seq) {
          setLoading(false);
          setSyncingLatest(false);
        }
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

  // Reload whenever query inputs or indicator toggles change
  useEffect(() => {
    void loadBars();
  }, [loadBars]);

  const toggleIndicator = (id: string) => {
    const nextIndicators = selectedIndicators.includes(id)
      ? selectedIndicators.filter((x) => x !== id)
      : [...selectedIndicators, id];
    updatePrefs({ selectedIndicators: nextIndicators });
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
              onClick={() => void loadBars({ refreshLatest: true, manualRefresh: true })}
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/12 px-2.5 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/22 transition cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${syncingLatest || loading ? "animate-spin text-cyan-300" : ""}`} />
              {syncingLatest ? "同步中..." : "同步最新"}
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
              }}
              onCatalogSynced={onDataChanged}
              placeholder="输入代码或名称，如 创业板指 / 道琼斯 / 纳斯达克 / 腾讯 / 茅台"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">K 线周期</label>
            <Select
              value={period}
              options={BACKTEST_PERIOD_OPTIONS}
              onChange={(v) => updatePrefs({ period: v })}
              buttonClassName="px-2.5 py-2 font-mono-num"
              ariaLabel="K 线周期"
            />
          </div>
          <TimeWindowSelect
            className="md:col-span-2"
            label="时间窗口"
            value={daysPreset}
            options={DAYS_OPTIONS}
            onChange={(v) => updatePrefs({ daysPreset: v })}
            buttonClassName="px-2.5 py-2"
            ariaLabel="时间窗口"
          />
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">复权口径</label>
            <Select
              value={adjust}
              options={BACKTEST_ADJUST_OPTIONS}
              onChange={(v) => updatePrefs({ adjust: v })}
              buttonClassName="px-2.5 py-2"
              ariaLabel="复权口径"
            />
          </div>
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-slate-400 mb-1">交易时段</label>
            <Select
              value={session}
              options={BACKTEST_SESSION_OPTIONS}
              onChange={(v) => updatePrefs({ session: v })}
              buttonClassName="px-2.5 py-2"
              ariaLabel="交易时段"
            />
          </div>
        </div>

        <CustomDateRangeRow
          visible={daysPreset === "custom"}
          layout="bar"
          label="自定义研究区间"
          startDate={startDate}
          endDate={endDate}
          onChange={(s, e) => updatePrefs({ startDate: s, endDate: e })}
        />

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
                  onClick={() => setSymbol(item.symbol)}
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
              onChange={(e) => updatePrefs({ autoSync: e.target.checked })}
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
          </div>
          <div className="flex items-center gap-2 text-[11px]">
            <button
              type="button"
              onClick={() => updatePrefs({ selectedIndicators: ["ma", "vol", "macd"] })}
              className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
            >
              经典默认
            </button>
            <span className="text-slate-700">·</span>
            <button
              type="button"
              onClick={() =>
                updatePrefs({ selectedIndicators: ["ma", "boll", "vol", "macd", "rsi"] })
              }
              className="text-emerald-400 hover:text-emerald-300 cursor-pointer"
            >
              全能看盘
            </button>
            <span className="text-slate-700">·</span>
            <button
              type="button"
              onClick={() => updatePrefs({ selectedIndicators: ["vol"] })}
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
            <div
              className="mt-1 font-mono-num text-[11px] text-slate-300 truncate"
              title={`${formatIsoShort(stats.earliest, barsResp.timezone)} → ${formatIsoShort(stats.latest, barsResp.timezone)}`}
            >
              {period === "day" || period === "week" || period === "month"
                ? `${formatIsoShort(stats.earliest, barsResp.timezone).slice(0, 10)} → ${formatIsoShort(stats.latest, barsResp.timezone).slice(0, 10)}`
                : `${formatIsoShort(stats.earliest, barsResp.timezone)} → ${formatIsoShort(stats.latest, barsResp.timezone)}`}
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
