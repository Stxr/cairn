import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowUpRight,
  BarChart3,
  CalendarDays,
  CheckCircle2,
  Clock,
  ExternalLink,
  Flame,
  History,
  Layers,
  Loader2,
  MessageSquare,
  Newspaper,
  Radio,
  RefreshCw,
  Share2,
  ShieldAlert,
  Sparkles,
  ThumbsUp,
  TrendingUp,
  XCircle,
} from "lucide-react";
import { Jin10IntelPanel } from "../components/Jin10IntelPanel";
import { Csi300EtfRatioChart } from "../components/charts/Csi300EtfRatioChart";
import { Alert } from "../components/ui/Alert";
import { RecentSymbolChips } from "../components/ui/RecentSymbolChips";
import { Select } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import { toast } from "../components/ui/Toast";
import { usePersistedRecord } from "../hooks/usePersistedState";
import { useRecentSymbols } from "../hooks/useRecentSymbols";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  formatSignedPct,
  marketBadgeStyle,
  safeExternalUrl,
} from "../lib/api";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  AiAnalysisResponse,
  AiHistoryResponse,
  AiStatus,
  CacheItem,
  Period,
  StrategyMeta,
  SymbolIntelResponse,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

const AI_PERIODS: readonly Period[] = ["1m", "5m", "15m", "30m", "1h", "day"];

interface NewsAiViewProps {
  active?: boolean;
  cacheItems: CacheItem[];
  universeSymbols: UniverseSymbolItem[];
  symbolNames?: Record<string, string>;
  strategies: StrategyMeta[];
  aiStatus: AiStatus | null;
  onOpenInWorkbench: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onAiConfigSaved?: () => void;
}

function verdictStyle(verdict: string): string {
  if (verdict === "BULLISH") return "bg-rose-500/20 text-rose-300 border-rose-500/40";
  if (verdict === "CAUTIOUSLY_BULLISH") return "bg-orange-500/15 text-orange-300 border-orange-500/35";
  if (verdict === "BEARISH") return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
  if (verdict === "CAUTIOUSLY_BEARISH") return "bg-teal-500/15 text-teal-300 border-teal-500/35";
  return "bg-slate-700/40 text-slate-200 border-slate-600/50";
}

function tempBarColor(temp: number): string {
  if (temp >= 75) return "bg-rose-400";
  if (temp >= 55) return "bg-amber-400";
  if (temp >= 35) return "bg-cyan-400";
  return "bg-emerald-400";
}

const INTEL_PREFS_STORAGE_KEY = "cairn.intel.prefs.v1";

type IntelSubView = "intel" | "jin10_feed" | "jin10_calendar" | "macro_csi300";

const INTEL_SUBVIEWS: readonly IntelSubView[] = [
  "intel",
  "jin10_feed",
  "jin10_calendar",
  "macro_csi300",
];

interface IntelPrefs {
  subView: IntelSubView;
  feedTab: "news" | "topics";
  aiPeriod: Period;
  historyScope: "all" | "symbol";
}

const DEFAULT_INTEL_PREFS: IntelPrefs = {
  subView: "intel",
  feedTab: "news",
  aiPeriod: "5m",
  historyScope: "all",
};

const VALID_AI_PERIODS = new Set<Period>(["1m", "5m", "15m", "30m", "1h", "day"]);
const VALID_SUBVIEWS = new Set<IntelSubView>(INTEL_SUBVIEWS);

function sanitizeIntelPrefs(raw: unknown): Partial<IntelPrefs> {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: Partial<IntelPrefs> = {};
  if (typeof obj.subView === "string" && VALID_SUBVIEWS.has(obj.subView as IntelSubView)) {
    out.subView = obj.subView as IntelSubView;
  }
  if (obj.feedTab === "news" || obj.feedTab === "topics") out.feedTab = obj.feedTab;
  if (typeof obj.aiPeriod === "string" && VALID_AI_PERIODS.has(obj.aiPeriod as Period)) {
    out.aiPeriod = obj.aiPeriod as Period;
  }
  if (obj.historyScope === "all" || obj.historyScope === "symbol") {
    out.historyScope = obj.historyScope;
  }
  return out;
}

export function NewsAiView({
  active = true,
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  aiStatus,
  onOpenInWorkbench,
  onResolveSymbolName,
  onAiConfigSaved,
}: NewsAiViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("intel"), []);
  const urlSymbolInit = initialQuery.get("symbol")?.trim().toUpperCase() || "";

  const [symbol, setSymbol] = useState<string>(
    () => urlSymbolInit || universeSymbols[0]?.symbol || cacheItems[0]?.symbol || "700.HK"
  );
  const { prefs: intelPrefs, setPref: setIntelPref, updatePrefs: updateIntelPrefs } =
    usePersistedRecord<IntelPrefs>(
      INTEL_PREFS_STORAGE_KEY,
      DEFAULT_INTEL_PREFS,
      sanitizeIntelPrefs
    );
  const { subView, feedTab, aiPeriod, historyScope } = intelPrefs;
  const setSubView = (v: IntelSubView) => setIntelPref("subView", v);
  const setFeedTab = (v: "news" | "topics") => setIntelPref("feedTab", v);
  const setAiPeriod = (v: Period) => setIntelPref("aiPeriod", v);
  const setHistoryScope = (v: "all" | "symbol") => setIntelPref("historyScope", v);

  useEffect(() => {
    const patch: Partial<IntelPrefs> = {};
    if (initialQuery.has("view")) {
      patch.subView = readEnumParam(initialQuery, "view", INTEL_SUBVIEWS, "intel");
    }
    if (initialQuery.has("feed")) {
      patch.feedTab = readEnumParam(initialQuery, "feed", ["news", "topics"] as const, "news");
    }
    if (initialQuery.has("period")) {
      patch.aiPeriod = readEnumParam<Period>(initialQuery, "period", AI_PERIODS, "5m");
    }
    if (initialQuery.has("scope")) {
      patch.historyScope = readEnumParam(initialQuery, "scope", ["all", "symbol"] as const, "all");
    }
    if (Object.keys(patch).length > 0) updateIntelPrefs(patch);
  }, [initialQuery, updateIntelPrefs]);

  const [intel, setIntel] = useState<SymbolIntelResponse | null>(null);
  const [intelLoading, setIntelLoading] = useState(false);
  const [intelError, setIntelError] = useState<string | null>(null);

  const [aiModel, setAiModel] = useState<string>(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState<string>(aiStatus?.thinking_level ?? "medium");
  const [savingDefault, setSavingDefault] = useState(false);
  const [analysis, setAnalysis] = useState<AiAnalysisResponse | null>(null);
  const [aiLoading, setAiLoading] = useState(false);

  const [historyData, setHistoryData] = useState<AiHistoryResponse | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);

  const fetchAiHistory = useCallback(
    async (scope: "all" | "symbol" = historyScope, targetSymbol?: string) => {
      setHistoryLoading(true);
      try {
        const sym = scope === "symbol" ? (targetSymbol ?? symbol).trim().toUpperCase() : undefined;
        const res = await api.getAiHistory({ symbol: sym, limit: 50 });
        setHistoryData(res);
      } catch {
        // non-blocking history panel
      } finally {
        setHistoryLoading(false);
      }
    },
    [historyScope, symbol]
  );

  useEffect(() => {
    void fetchAiHistory(historyScope, symbol);
  }, [fetchAiHistory, historyScope, symbol]);

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  const handleSaveDefaultModel = async () => {
    if (!aiModel.trim()) return;
    setSavingDefault(true);
    try {
      const updated = await api.updateAiConfig({ model: aiModel.trim(), thinking_level: aiThinking });
      toast.success(`已设为三端默认 AI 模型`, {
        description: `${updated.model} (${updated.thinking_level}) · 同步生效于 Web / CLI / 飞书`,
      });
      onAiConfigSaved?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSavingDefault(false);
    }
  };

  const {
    items: recentSymbols,
    record: recordRecentSymbol,
    remove: removeRecentSymbol,
  } = useRecentSymbols("cairn.recent_symbols.news.v1", 5);

  const fetchIntel = useCallback(
    async (targetSymbol?: string, forceRefresh = false) => {
      const sym = (targetSymbol ?? symbol).trim().toUpperCase();
      if (!sym) return;
      setIntelLoading(true);
      setIntelError(null);
      try {
        const res = await api.getNews({
          symbol: sym,
          limit: 30,
          include_topics: true,
          include_temps: true,
          force_refresh: forceRefresh,
        });
        setIntel(res);
        recordRecentSymbol(sym, symbolNames?.[sym]);
        if (forceRefresh) {
          toast.success(`已刷新 ${res.symbol} 长桥资讯`, {
            description: `${res.news_count} 条个股资讯 · ${res.topics_count} 条社区讨论`,
          });
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        setIntelError(msg);
        if (forceRefresh) {
          toast.error(msg);
        }
      } finally {
        setIntelLoading(false);
      }
    },
    [symbol]
  );

  useEffect(() => {
    void fetchIntel(symbol, false);
  }, []);

  useTabQuerySync(
    "intel",
    active,
    subView !== "intel"
      ? { view: subView }
      : {
          symbol: symbol.trim().toUpperCase() || undefined,
          feed: feedTab !== "news" ? feedTab : undefined,
          period: aiPeriod !== "5m" ? aiPeriod : undefined,
          scope: historyScope !== "all" ? historyScope : undefined,
        },
    (params) => {
      const nextView = readEnumParam(params, "view", INTEL_SUBVIEWS, "intel");
      setSubView(nextView);
      const nextSym = params.get("symbol")?.trim().toUpperCase();
      if (nextSym && nextSym !== symbol) {
        setSymbol(nextSym);
        void fetchIntel(nextSym, false);
      }
      setFeedTab(readEnumParam(params, "feed", ["news", "topics"] as const, "news"));
      setAiPeriod(readEnumParam<Period>(params, "period", AI_PERIODS, "5m"));
      setHistoryScope(readEnumParam(params, "scope", ["all", "symbol"] as const, "all"));
    }
  );

  const handleRunAiAnalysis = async () => {
    const sym = symbol.trim().toUpperCase();
    if (!sym) return;
    setAiLoading(true);
    try {
      const res = await api.analyzeWithAi({
        symbol: sym,
        period: aiPeriod,
        days: aiPeriod === "day" ? 90 : 7,
        auto_sync: true,
        run_backtest: true,
        model: aiModel || null,
        thinking_level: aiThinking || null,
      });
      setAnalysis(res);
      void fetchAiHistory(historyScope, sym);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setAiLoading(false);
    }
  };

  const activeFeed = feedTab === "news" ? intel?.news ?? [] : intel?.topics ?? [];
  const tempEntries = useMemo(() => {
    const temps = intel?.market_temperatures ?? {};
    return (["HK", "US", "CN"] as const)
      .map((m) => temps[m])
      .filter((x): x is NonNullable<typeof x> => Boolean(x));
  }, [intel]);

  const strategyNameMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const s of strategies) map[s.type] = s.display_name;
    return map;
  }, [strategies]);

  return (
    <div className="space-y-5">
      {/* Sub-view Switcher: Stock Intel & AI vs Jin10 Feed/Calendar vs Macro CSI 300 ETF Ratio */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex flex-wrap rounded-xl bg-slate-900/85 p-1 border border-slate-800/90 gap-1">
          <button
            type="button"
            onClick={() => setSubView("intel")}
            className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              subView === "intel"
                ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            <Sparkles className="w-3.5 h-3.5" />
            个股资讯与 AI 深度研判
          </button>
          <button
            type="button"
            onClick={() => setSubView("jin10_feed")}
            className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              subView === "jin10_feed"
                ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            <Radio className="w-3.5 h-3.5" />
            金十 7×24 快讯与资讯
          </button>
          <button
            type="button"
            onClick={() => setSubView("jin10_calendar")}
            className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              subView === "jin10_calendar"
                ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            <CalendarDays className="w-3.5 h-3.5" />
            本周财经日历
          </button>
          <button
            type="button"
            onClick={() => setSubView("macro_csi300")}
            className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              subView === "macro_csi300"
                ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            <Layers className="w-3.5 h-3.5" />
            宏观看板 · 沪深300 ETF 市值占比
          </button>
        </div>
      </div>

      {subView === "macro_csi300" ? (
        <Csi300EtfRatioChart />
      ) : subView === "jin10_feed" ? (
        <Jin10IntelPanel mode="feed" />
      ) : subView === "jin10_calendar" ? (
        <Jin10IntelPanel mode="calendar" />
      ) : (
        <>
      {/* Top Bar: Symbol Selector + AI Provider Readiness */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-3 flex-1 min-w-[260px]">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-500/15 text-indigo-300 border border-indigo-500/30">
              <Sparkles className="w-4 h-4" />
            </span>
            <div>
              <h2 className="text-sm font-semibold text-slate-100">长桥资讯与 AI 投研中心</h2>
              <p className="text-[11px] text-slate-500">
                实时拉取 Longbridge 个股新闻、社区热议与三地市场温度，并联动可插拔 AI 引擎做量价+资讯研判
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 ml-auto sm:ml-4">
            <SymbolInput
              className="w-56"
              inputClassName="py-1.5"
              value={symbol}
              symbolName={symbolNames?.[symbol.trim().toUpperCase()]}
              onChange={setSymbol}
              onSelectItem={(item) => {
                if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                recordRecentSymbol(item.symbol, item.name);
                void fetchIntel(item.symbol, false);
              }}
              onCatalogSynced={onAiConfigSaved}
              placeholder="输入代码或名称如 工业富联 / AMD"
            />
            <button
              type="button"
              disabled={intelLoading}
              onClick={() => void fetchIntel(symbol, true)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50 transition cursor-pointer"
            >
              {intelLoading ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <RefreshCw className="w-3.5 h-3.5" />
              )}
              拉取资讯
            </button>
          </div>
        </div>

        <RecentSymbolChips
          items={recentSymbols}
          activeSymbol={symbol}
          symbolNames={symbolNames}
          label="最近查询："
          onSelect={(sym) => {
            setSymbol(sym);
            recordRecentSymbol(sym, symbolNames?.[sym]);
            void fetchIntel(sym, false);
          }}
          onRemove={removeRecentSymbol}
        />
      </div>

      {/* Three-Market Temperature Strip */}
      {tempEntries.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          {tempEntries.map((t) => (
            <div
              key={t.market}
              className="rounded-xl border border-slate-800/80 bg-[#0d1424] px-4 py-3 space-y-2"
            >
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <span className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold ${marketBadgeStyle(t.market)}`}>
                    {t.market}
                  </span>
                  <span className="text-xs font-semibold text-slate-200">
                    {t.market === "HK" ? "港股市场温度" : t.market === "US" ? "美股市场温度" : "A 股市场温度"}
                  </span>
                </div>
                <span className="text-base font-bold font-mono-num text-slate-100">
                  {t.temperature}
                  <span className="text-[11px] font-normal text-slate-500"> / 100</span>
                </span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                <div
                  className={`h-full rounded-full transition-all ${tempBarColor(t.temperature)}`}
                  style={{ width: `${Math.max(4, Math.min(100, t.temperature))}%` }}
                />
              </div>
              <div className="flex items-center justify-between text-[11px] text-slate-400">
                <span>{t.description || "温度平稳"}</span>
                <span className="font-mono-num">
                  估值 <strong className="text-slate-200">{t.valuation}</strong> · 情绪{" "}
                  <strong className="text-slate-200">{t.sentiment}</strong>
                </span>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Main Split: Left Longbridge News/Topics (7 cols), Right AI Intel Panel (5 cols) */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
        {/* Left: Longbridge News & Topics Feed */}
        <section className="xl:col-span-7 rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setFeedTab("news")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                  feedTab === "news"
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Newspaper className="w-3.5 h-3.5" />
                长桥个股资讯 ({intel?.news_count ?? 0})
              </button>
              <button
                type="button"
                onClick={() => setFeedTab("topics")}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition cursor-pointer ${
                  feedTab === "topics"
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Flame className="w-3.5 h-3.5" />
                社区热议 ({intel?.topics_count ?? 0})
              </button>
            </div>
            {intel && (
              <span className="text-[11px] text-slate-500 font-mono-num">
                {intel.symbol} · 更新于 {formatIsoShort(intel.fetched_at)}
              </span>
            )}
          </div>

          {intelError && (
            <div className="m-4">
              <Alert tone="error" compact dismissible onDismiss={() => setIntelError(null)}>
                {intelError}
              </Alert>
            </div>
          )}

          <div className="divide-y divide-slate-800/65 max-h-[760px] overflow-y-auto">
            {intelLoading && activeFeed.length === 0 ? (
              <div className="py-16 flex flex-col items-center justify-center gap-2 text-xs text-slate-400">
                <Loader2 className="w-5 h-5 animate-spin text-cyan-400" />
                正在从 Longbridge 拉取 {symbol} 实时资讯...
              </div>
            ) : activeFeed.length === 0 ? (
              <div className="py-16 text-center text-xs text-slate-500">
                暂无 {symbol} 的{feedTab === "news" ? "个股资讯" : "社区讨论"}，可切换标的或点击「拉取资讯」重试
              </div>
            ) : (
              activeFeed.map((item) => {
                const href = safeExternalUrl(item.url);
                const cleanTitle = cleanLongbridgeText(item.title);
                const cleanDesc = cleanLongbridgeText(item.description);
                const headline = cleanTitle || cleanDesc || `${intel?.symbol ?? symbol} 长桥动态`;
                const bodyText = cleanTitle ? cleanDesc : "";

                const inner = (
                  <>
                    <div className="flex items-start justify-between gap-3">
                      <div className="text-[13px] font-medium text-slate-100 group-hover:text-cyan-300 group-hover:underline underline-offset-2 leading-snug transition inline-flex items-start gap-1.5 min-w-0">
                        <span className={cleanTitle ? "" : "line-clamp-2"}>{headline}</span>
                        {href && (
                          <ExternalLink className="w-3.5 h-3.5 shrink-0 mt-0.5 text-slate-400 group-hover:text-cyan-300 transition" />
                        )}
                      </div>
                      <span className="text-[11px] text-slate-500 font-mono-num whitespace-nowrap shrink-0">
                        {formatIsoShort(item.published_at)}
                      </span>
                    </div>
                    {bodyText && (
                      <p className="text-xs text-slate-400 leading-relaxed line-clamp-3">
                        {bodyText}
                      </p>
                    )}
                    <div className="flex items-center justify-between gap-4 pt-0.5 text-[11px] text-slate-500 font-mono-num">
                      <div className="flex items-center gap-4">
                        <span className="inline-flex items-center gap-1">
                          <ThumbsUp className="w-3 h-3" /> {item.likes_count}
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <MessageSquare className="w-3 h-3" /> {item.comments_count}
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <Share2 className="w-3 h-3" /> {item.shares_count}
                        </span>
                      </div>
                      {href && (
                        <span className="font-sans text-[10px] text-cyan-400/0 group-hover:text-cyan-300/90 transition">
                          在新标签打开原文 ↗
                        </span>
                      )}
                    </div>
                  </>
                );

                return href ? (
                  <a
                    key={`${item.kind}-${item.id}`}
                    href={href}
                    target="_blank"
                    rel="noopener noreferrer"
                    title={href}
                    className="group block px-4 py-3.5 hover:bg-slate-800/45 transition space-y-1.5 cursor-pointer no-underline"
                  >
                    {inner}
                  </a>
                ) : (
                  <article
                    key={`${item.kind}-${item.id}`}
                    className="px-4 py-3.5 space-y-1.5"
                  >
                    {inner}
                  </article>
                );
              })
            )}
          </div>
        </section>

        {/* Right: Pluggable AI Volume-Price + News Synthesis Panel */}
        <aside className="xl:col-span-5 rounded-xl border border-indigo-500/25 bg-[#0d1424] p-4 space-y-4 xl:sticky xl:top-20">
          <div className="flex items-center justify-between border-b border-slate-800/80 pb-3">
            <div className="flex items-center gap-2">
              <span className="inline-flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-500/20 text-indigo-300 border border-indigo-500/35">
                <Sparkles className="w-4 h-4" />
              </span>
              <div>
                <h3 className="text-sm font-semibold text-slate-100">AI 量价 + 资讯深度研判</h3>
                <div className="text-[10px] text-slate-400">
                  引擎：{aiStatus?.provider_label ?? "LLM Provider"} ·{" "}
                  <span className={aiStatus?.configured ? "text-emerald-400" : "text-amber-300"}>
                    {aiStatus?.configured ? "API Key 已就绪" : "未配置密钥"}
                  </span>
                </div>
              </div>
            </div>
            <span className="px-2 py-0.5 rounded-full text-[10px] bg-indigo-500/15 text-indigo-200 border border-indigo-500/30">
              {symbolNames?.[symbol.trim().toUpperCase()] ? (
                <>
                  <span className="font-sans font-medium">
                    {symbolNames[symbol.trim().toUpperCase()]}
                  </span>
                  <span className="ml-1 font-mono-num text-indigo-300/80">{symbol}</span>
                </>
              ) : (
                <span className="font-mono-num text-indigo-300">{symbol}</span>
              )}
            </span>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-12 gap-2">
            <div className="sm:col-span-6">
              <label className="block text-[11px] text-slate-400 mb-1">分析模型</label>
              <Select
                value={aiModel}
                options={(aiStatus?.available_models ?? ["gemini-4-neon"]).map((m) => ({ value: m, label: m }))}
                onChange={setAiModel}
                searchable
                recentStorageKey="cairn.recent.ai_models.v1"
                maxRecent={4}
                recentCompact
                showRecentHint={false}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="分析模型"
              />
            </div>
            <div className="sm:col-span-3">
              <label className="block text-[11px] text-slate-400 mb-1">思考档位</label>
              <Select
                value={aiThinking}
                options={(aiStatus?.available_thinking_levels ?? ["low", "medium", "high", "off"]).map((lv) => ({
                  value: lv,
                  label: lv,
                }))}
                onChange={setAiThinking}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="思考档位"
              />
            </div>
            <div className="sm:col-span-3">
              <label className="block text-[11px] text-slate-400 mb-1">量价周期</label>
              <Select
                value={aiPeriod}
                options={(["1m", "5m", "15m", "30m", "1h", "day"] as Period[]).map((p) => ({ value: p, label: p }))}
                onChange={setAiPeriod}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="量价周期"
              />
            </div>
          </div>

          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] text-slate-500">
              修改后可一键保存为 Web / CLI / 飞书全局默认
            </span>
            <button
              type="button"
              disabled={savingDefault}
              onClick={() => void handleSaveDefaultModel()}
              className="text-[11px] text-indigo-300 hover:text-indigo-200 underline underline-offset-2 disabled:opacity-50 shrink-0 cursor-pointer"
            >
              {savingDefault ? "保存中..." : "设为全局默认"}
            </button>
          </div>

          <button
            type="button"
            disabled={aiLoading || !aiStatus?.configured}
            onClick={() => void handleRunAiAnalysis()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-indigo-500 via-sky-500 to-emerald-500 px-4 py-2.5 text-xs font-semibold text-slate-950 shadow-lg shadow-indigo-500/20 hover:brightness-110 disabled:opacity-50 transition cursor-pointer"
          >
            {aiLoading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Sparkles className="w-4 h-4" />}
            {aiLoading ? "AI 正在综合分析量价与长桥资讯..." : `启动 ${symbol} AI 深度研判`}
          </button>

          {analysis ? (
            <div className="space-y-3.5 pt-1">
              {/* Verdict Header */}
              <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-3.5 space-y-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span
                    className={`px-2.5 py-1 rounded-full text-xs font-bold border ${verdictStyle(
                      analysis.verdict
                    )}`}
                  >
                    {analysis.verdict_label} ({analysis.verdict})
                  </span>
                  <span className="text-[11px] font-mono-num text-slate-400">
                    置信度 <strong className="text-cyan-300">{(analysis.confidence * 100).toFixed(0)}%</strong> · 情绪{" "}
                    <strong className={analysis.sentiment_score >= 0 ? "text-rose-400" : "text-emerald-400"}>
                      {analysis.sentiment_score >= 0 ? "+" : ""}
                      {analysis.sentiment_score.toFixed(2)}
                    </strong>
                  </span>
                </div>
                <div className="text-sm font-semibold text-slate-100 leading-snug">{analysis.headline}</div>
                <div className="text-[10px] text-slate-500 font-mono-num">
                  {analysis.provider_label} · {analysis.model}
                  {analysis.thinking_level ? ` (${analysis.thinking_level})` : ""} · 融合 {analysis.news_used} 条资讯 / {analysis.topics_used} 条讨论
                  {(analysis.jin10_calendar_used || analysis.jin10_flashes_used)
                    ? ` · 金十宏观 ${analysis.jin10_calendar_used ?? 0} 日历 / ${analysis.jin10_flashes_used ?? 0} 快讯`
                    : ""}
                </div>
              </div>

              {/* Volume-Price Snapshot Chips */}
              {analysis.volume_price_snapshot && Number(analysis.volume_price_snapshot.bars_count ?? 0) > 0 && (
                <div className="grid grid-cols-3 gap-2 font-mono-num text-[11px]">
                  <div className="rounded-lg bg-slate-900/75 border border-slate-800 px-2.5 py-1.5">
                    <div className="text-[10px] text-slate-500 font-sans">最新价 / VWAP</div>
                    <div className="text-slate-100 font-semibold">
                      {analysis.volume_price_snapshot.latest_close} / {analysis.volume_price_snapshot.vwap_30}
                    </div>
                  </div>
                  <div className="rounded-lg bg-slate-900/75 border border-slate-800 px-2.5 py-1.5">
                    <div className="text-[10px] text-slate-500 font-sans">RVOL / CMF</div>
                    <div className="text-cyan-300 font-semibold">
                      {analysis.volume_price_snapshot.rvol_20}x / {analysis.volume_price_snapshot.cmf_20 ?? "—"}
                    </div>
                  </div>
                  <div className="rounded-lg bg-slate-900/75 border border-slate-800 px-2.5 py-1.5">
                    <div className="text-[10px] text-slate-500 font-sans">MFI / OBV</div>
                    <div className="text-emerald-300 font-semibold">
                      {analysis.volume_price_snapshot.mfi_14 ?? "—"} · {String(analysis.volume_price_snapshot.obv_trend ?? "")}
                    </div>
                  </div>
                </div>
              )}

              {/* Volume-Price Diagnosis */}
              <div className="rounded-lg border border-slate-800/90 bg-slate-900/50 p-3 space-y-1">
                <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-cyan-300">
                  <TrendingUp className="w-3.5 h-3.5" />
                  量价配合诊断
                </div>
                <p className="text-xs text-slate-300 leading-relaxed">{analysis.volume_price_diagnosis}</p>
              </div>

              {/* Key Levels */}
              {(analysis.key_levels?.support != null || analysis.key_levels?.resistance != null) && (
                <div className="grid grid-cols-2 gap-2 font-mono-num text-xs">
                  <div className="rounded-lg border border-emerald-500/25 bg-emerald-500/8 px-3 py-2">
                    <div className="text-[10px] text-emerald-400/80 font-sans">关键支撑位</div>
                    <div className="text-emerald-300 font-semibold mt-0.5">
                      {analysis.key_levels.support ?? "—"}
                    </div>
                  </div>
                  <div className="rounded-lg border border-rose-500/25 bg-rose-500/8 px-3 py-2">
                    <div className="text-[10px] text-rose-400/80 font-sans">关键阻力位</div>
                    <div className="text-rose-300 font-semibold mt-0.5">
                      {analysis.key_levels.resistance ?? "—"}
                    </div>
                  </div>
                </div>
              )}

              {/* News Catalysts */}
              {analysis.news_catalysts.length > 0 && (
                <div className="space-y-1.5">
                  <div className="text-[11px] font-semibold text-slate-300">资讯与事件催化提炼</div>
                  <ul className="space-y-1.5">
                    {analysis.news_catalysts.map((c, idx) => (
                      <li
                        key={idx}
                        className="flex items-start gap-2 rounded-lg bg-slate-900/60 border border-slate-800/80 px-2.5 py-2 text-xs text-slate-300"
                      >
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] font-semibold shrink-0 ${
                            c.impact === "POSITIVE"
                              ? "bg-rose-500/15 text-rose-300"
                              : c.impact === "NEGATIVE"
                              ? "bg-emerald-500/15 text-emerald-300"
                              : "bg-slate-800 text-slate-400"
                          }`}
                        >
                          {c.impact === "POSITIVE" ? "利好" : c.impact === "NEGATIVE" ? "利空" : "中性"}
                        </span>
                        <span className="leading-snug">{c.point}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Risks */}
              {analysis.risks.length > 0 && (
                <div className="rounded-lg border border-amber-500/25 bg-amber-500/8 p-3 space-y-1">
                  <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-300">
                    <ShieldAlert className="w-3.5 h-3.5" />
                    风险提示
                  </div>
                  <ul className="list-disc list-inside text-xs text-amber-100/85 space-y-0.5">
                    {analysis.risks.map((r, idx) => (
                      <li key={idx}>{r}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Recommended Strategy One-Click Backtest */}
              <div className="rounded-xl border border-cyan-500/30 bg-cyan-500/10 p-3 space-y-2.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-[11px] text-cyan-300 font-semibold">
                      推荐策略：{strategyNameMap[analysis.recommended_strategy.type] ?? analysis.recommended_strategy.type}
                    </div>
                    <p className="text-[11px] text-slate-300 mt-0.5 leading-snug">
                      {analysis.recommended_strategy.reason}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() =>
                      onOpenInWorkbench({
                        symbol: analysis.symbol,
                        period: (analysis.period as Period) || aiPeriod,
                        strategyType: analysis.recommended_strategy.type,
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg bg-cyan-500/25 border border-cyan-400/40 px-3 py-1.5 text-xs font-semibold text-cyan-100 hover:bg-cyan-500/35 shrink-0 transition cursor-pointer"
                  >
                    去回测
                    <ArrowUpRight className="w-3.5 h-3.5" />
                  </button>
                </div>

                {analysis.backtest_verification?.recommended_strategy_metrics && (
                  <div className="grid grid-cols-4 gap-1.5 pt-2 border-t border-cyan-500/20 font-mono-num text-[10px]">
                    <div className="rounded bg-slate-950/50 px-2 py-1">
                      <div className="text-slate-400 font-sans">实测收益</div>
                      <div
                        className={`font-semibold ${
                          analysis.backtest_verification.recommended_strategy_metrics.total_return_pct >= 0
                            ? "text-rose-300"
                            : "text-emerald-300"
                        }`}
                      >
                        {formatSignedPct(analysis.backtest_verification.recommended_strategy_metrics.total_return_pct)}
                      </div>
                    </div>
                    <div className="rounded bg-slate-950/50 px-2 py-1">
                      <div className="text-slate-400 font-sans">夏普</div>
                      <div className="text-cyan-200 font-semibold">
                        {analysis.backtest_verification.recommended_strategy_metrics.sharpe_ratio.toFixed(2)}
                      </div>
                    </div>
                    <div className="rounded bg-slate-950/50 px-2 py-1">
                      <div className="text-slate-400 font-sans">胜率 / 笔</div>
                      <div className="text-slate-200 font-semibold">
                        {analysis.backtest_verification.recommended_strategy_metrics.win_rate_pct.toFixed(0)}% /{" "}
                        {analysis.backtest_verification.recommended_strategy_metrics.total_trades}
                      </div>
                    </div>
                    <div className="rounded bg-slate-950/50 px-2 py-1">
                      <div className="text-slate-400 font-sans">最大回撤</div>
                      <div className="text-amber-300 font-semibold">
                        -{analysis.backtest_verification.recommended_strategy_metrics.max_drawdown_pct.toFixed(2)}%
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Auto Backtest Verification Benchmark Table */}
              {analysis.backtest_verification && (
                <div className="rounded-lg border border-slate-800/90 bg-slate-900/55 p-3 space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <div className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-indigo-300">
                      <BarChart3 className="w-3.5 h-3.5" />
                      自动策略回测验证（{analysis.backtest_verification.bars_count} 根 {analysis.backtest_verification.period} K线）
                    </div>
                    {analysis.backtest_verification.buy_hold_return_pct != null && (
                      <span className="text-[10px] font-mono-num text-slate-400">
                        买入持有{" "}
                        <strong
                          className={
                            analysis.backtest_verification.buy_hold_return_pct >= 0
                              ? "text-rose-400"
                              : "text-emerald-400"
                          }
                        >
                          {formatSignedPct(analysis.backtest_verification.buy_hold_return_pct)}
                        </strong>
                      </span>
                    )}
                  </div>
                  {analysis.backtest_verification.strategies.length === 0 ? (
                    <p className="text-[11px] text-slate-500">
                      {analysis.backtest_verification.skipped_reason ?? "暂无足够 K 线执行策略回测"}
                    </p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-[11px] font-mono-num">
                        <thead>
                          <tr className="text-[10px] text-slate-500 font-sans border-b border-slate-800">
                            <th className="py-1 text-left font-medium">策略</th>
                            <th className="py-1 text-right font-medium">收益</th>
                            <th className="py-1 text-right font-medium">夏普</th>
                            <th className="py-1 text-right font-medium">胜率</th>
                            <th className="py-1 text-right font-medium">回撤</th>
                            <th className="py-1 text-right font-medium">笔数</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800/60">
                          {analysis.backtest_verification.strategies.map((row) => {
                            const isRec = row.strategy_type === analysis.recommended_strategy.type;
                            return (
                              <tr
                                key={row.strategy_type}
                                onClick={() =>
                                  onOpenInWorkbench({
                                    symbol: analysis.symbol,
                                    period: (analysis.period as Period) || aiPeriod,
                                    strategyType: row.strategy_type,
                                  })
                                }
                                title="点击在回测工作台展开该策略 K 线复盘"
                                className={`cursor-pointer transition hover:bg-slate-800/60 ${
                                  isRec ? "bg-cyan-500/10" : ""
                                }`}
                              >
                                <td className="py-1.5 pr-2 font-sans text-slate-200 whitespace-nowrap">
                                  <span className="text-[10px] text-slate-500 mr-1">#{row.rank}</span>
                                  {row.display_name}
                                  {isRec && (
                                    <span className="ml-1 px-1 py-0.5 rounded bg-cyan-500/20 text-cyan-300 text-[9px] font-semibold">
                                      AI推荐
                                    </span>
                                  )}
                                </td>
                                <td
                                  className={`py-1.5 text-right font-semibold ${
                                    row.total_return_pct >= 0 ? "text-rose-400" : "text-emerald-400"
                                  }`}
                                >
                                  {formatSignedPct(row.total_return_pct)}
                                </td>
                                <td className="py-1.5 text-right text-slate-300">{row.sharpe_ratio.toFixed(2)}</td>
                                <td className="py-1.5 text-right text-slate-300">{row.win_rate_pct.toFixed(0)}%</td>
                                <td className="py-1.5 text-right text-amber-300/90">
                                  -{row.max_drawdown_pct.toFixed(1)}%
                                </td>
                                <td className="py-1.5 text-right text-slate-400">{row.total_trades}</td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="rounded-lg border border-dashed border-slate-800 bg-slate-900/30 p-8 text-center space-y-1.5">
              <p className="text-xs font-medium text-slate-300">
                点击上方按钮，自动结合 {symbol} 的本地/实时 K 线量价特征、内置策略自动回测与长桥资讯生成深度研判
              </p>
              <p className="text-[11px] text-slate-300/90">
                也可在「回测工作台」中选择{" "}
                <code className="inline-flex items-center gap-1 text-indigo-300">
                  <Sparkles className="w-3 h-3 shrink-0" />
                  AI 量价资讯融合 (ai_fusion)
                </code>{" "}
                直接执行历史回测验证
              </p>
            </div>
          )}
        </aside>
      </div>

      {/* Forward Accuracy Tracking & Historical AI Analyses Ledger */}
      <section className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
          <div className="flex items-center gap-2">
            <History className="w-4 h-4 text-indigo-300" />
            <div>
              <h3 className="text-sm font-semibold text-slate-100">AI 研判准度追踪（前向真实走势验证）</h3>
              <p className="text-[11px] text-slate-500">
                每次研判自动入库，结合后续本地 K 线自动核算实际涨跌与方向命中率（零额外 API 消耗）
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <div className="inline-flex rounded-lg bg-slate-900/90 p-0.5 border border-slate-800 text-[11px]">
              <button
                type="button"
                onClick={() => setHistoryScope("all")}
                className={`px-2.5 py-1 rounded-md font-medium transition cursor-pointer ${
                  historyScope === "all" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                }`}
              >
                全部标的
              </button>
              <button
                type="button"
                onClick={() => setHistoryScope("symbol")}
                className={`px-2.5 py-1 rounded-md font-medium transition cursor-pointer ${
                  historyScope === "symbol" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                }`}
              >
                仅 {symbol}
              </button>
            </div>
            <button
              type="button"
              disabled={historyLoading}
              onClick={() => void fetchAiHistory(historyScope, symbol)}
              className="p-1.5 rounded-lg border border-slate-800 bg-slate-900/80 text-slate-400 hover:text-slate-200 disabled:opacity-50 transition cursor-pointer"
              title="重新核算研判准度"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${historyLoading ? "animate-spin text-cyan-400" : ""}`} />
            </button>
          </div>
        </div>

        {/* Summary KPIs */}
        {historyData && (
          <div className="p-4 space-y-4">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3 font-mono-num">
              <div className="rounded-lg border border-slate-800 bg-slate-900/60 px-3 py-2.5">
                <div className="text-[10px] font-sans text-slate-400">方向命中率（看多 / 看空）</div>
                <div className="text-lg font-bold text-cyan-300 mt-0.5">
                  {historyData.summary.hit_rate_pct != null ? `${historyData.summary.hit_rate_pct.toFixed(1)}%` : "—"}
                </div>
                <div className="text-[10px] text-slate-500 font-sans">
                  命中 {historyData.summary.hit_count} / 已验证 {historyData.summary.directional_evaluated_count} 条
                </div>
              </div>

              <div className="rounded-lg border border-slate-800 bg-slate-900/60 px-3 py-2.5">
                <div className="text-[10px] font-sans text-slate-400">高置信度（≥70%）命中率</div>
                <div className="text-lg font-bold text-emerald-300 mt-0.5">
                  {historyData.summary.high_conf_hit_rate_pct != null
                    ? `${historyData.summary.high_conf_hit_rate_pct.toFixed(1)}%`
                    : "—"}
                </div>
                <div className="text-[10px] text-slate-500 font-sans">
                  命中 {historyData.summary.high_conf_hit_count} / 已验证 {historyData.summary.high_conf_evaluated_count} 条
                </div>
              </div>

              <div className="rounded-lg border border-slate-800 bg-slate-900/60 px-3 py-2.5">
                <div className="text-[10px] font-sans text-slate-400">平均方向收益</div>
                <div
                  className={`text-lg font-bold mt-0.5 ${
                    historyData.summary.avg_directional_return_pct == null
                      ? "text-slate-400"
                      : historyData.summary.avg_directional_return_pct >= 0
                      ? "text-rose-400"
                      : "text-emerald-400"
                  }`}
                >
                  {historyData.summary.avg_directional_return_pct != null
                    ? formatSignedPct(historyData.summary.avg_directional_return_pct)
                    : "—"}
                </div>
                <div className="text-[10px] text-slate-500 font-sans">看多取涨跌幅 · 看空取反向涨跌幅</div>
              </div>

              <div className="rounded-lg border border-slate-800 bg-slate-900/60 px-3 py-2.5">
                <div className="text-[10px] font-sans text-slate-400">研判台账样本量</div>
                <div className="text-lg font-bold text-slate-100 mt-0.5">{historyData.summary.total_count}</div>
                <div className="text-[10px] text-slate-500 font-sans">
                  已出后续K线 {historyData.summary.evaluated_count} · 待验证 {historyData.summary.pending_count}
                </div>
              </div>
            </div>

            {/* Per-model breakdown chips */}
            {historyData.summary.by_model.length > 0 && (
              <div className="flex flex-wrap items-center gap-2 text-[11px]">
                <span className="text-slate-500">按模型统计：</span>
                {historyData.summary.by_model.map((m) => (
                  <span
                    key={`${m.model}-${m.thinking_level}`}
                    className="inline-flex items-center gap-1.5 rounded-md border border-slate-800 bg-slate-900/75 px-2.5 py-1 font-mono-num text-slate-300"
                  >
                    <span className="text-indigo-300">{m.model}</span>
                    {m.thinking_level && <span className="text-slate-500">({m.thinking_level})</span>}
                    <span className="text-slate-500">·</span>
                    <span>
                      命中率{" "}
                      <strong className="text-cyan-300">
                        {m.hit_rate_pct != null ? `${m.hit_rate_pct.toFixed(1)}%` : "待验证"}
                      </strong>
                    </span>
                    <span className="text-slate-500">
                      ({m.hit_count}/{m.directional_evaluated})
                    </span>
                  </span>
                ))}
              </div>
            )}

            {/* Records Table */}
            {historyData.items.length === 0 ? (
              <div className="py-10 text-center text-xs text-slate-500">
                暂无 AI 研判历史记录。点击上方「启动 AI 深度研判」后会自动落盘，待后续同步新 K 线即可自动打分验证。
              </div>
            ) : (
              <div className="overflow-x-auto rounded-lg border border-slate-800/80">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="bg-slate-900/70 text-[11px] text-slate-400 border-b border-slate-800">
                      <th className="px-3 py-2 text-left font-medium">研判时间</th>
                      <th className="px-3 py-2 text-left font-medium">标的 / 周期</th>
                      <th className="px-3 py-2 text-left font-medium">研判结论</th>
                      <th className="px-3 py-2 text-right font-medium">基准价 → 最新价</th>
                      <th className="px-3 py-2 text-right font-medium">实际涨跌 / 方向收益</th>
                      <th className="px-3 py-2 text-center font-medium">事后验证</th>
                      <th className="px-3 py-2 text-left font-medium">推荐策略 / 回测最优</th>
                      <th className="px-3 py-2 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70">
                    {historyData.items.map((item) => {
                      const ev = item.evaluation;
                      return (
                        <tr key={item.analysis_id} className="hover:bg-slate-800/35 transition">
                          <td className="px-3 py-2.5 whitespace-nowrap font-mono-num text-[11px] text-slate-400">
                            <div>{formatIsoShort(item.created_at)}</div>
                            <div className="text-[10px] text-slate-500">
                              {item.model}
                              {item.thinking_level ? ` · ${item.thinking_level}` : ""}
                            </div>
                          </td>
                          <td className="px-3 py-2.5 whitespace-nowrap">
                            {symbolNames?.[item.symbol] ? (
                              <>
                                <div className="font-semibold text-slate-100">
                                  {symbolNames[item.symbol]}
                                  <span className="ml-1.5 px-1.5 py-0.5 rounded bg-slate-800 text-[10px] text-slate-300 font-mono-num font-normal">
                                    {item.period}
                                  </span>
                                </div>
                                <div className="text-[10px] font-mono-num text-slate-500">{item.symbol}</div>
                              </>
                            ) : (
                              <div className="font-mono-num font-semibold text-slate-100">
                                {item.symbol}
                                <span className="ml-1.5 px-1.5 py-0.5 rounded bg-slate-800 text-[10px] text-slate-300 font-normal">
                                  {item.period}
                                </span>
                              </div>
                            )}
                          </td>
                          <td className="px-3 py-2.5 max-w-[260px]">
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span
                                className={`px-1.5 py-0.5 rounded text-[10px] font-semibold border ${verdictStyle(
                                  item.verdict
                                )}`}
                              >
                                {item.verdict_label || item.verdict}
                              </span>
                              <span className="text-[10px] font-mono-num text-cyan-300">
                                {(item.confidence * 100).toFixed(0)}%
                              </span>
                            </div>
                            <div className="text-[11px] text-slate-300 truncate mt-0.5" title={item.headline}>
                              {item.headline}
                            </div>
                          </td>
                          <td className="px-3 py-2.5 text-right whitespace-nowrap font-mono-num text-[11px]">
                            <div className="text-slate-200">
                              {item.base_price != null ? item.base_price : "—"} →{" "}
                              <span className="text-slate-100 font-semibold">
                                {ev.latest_price != null ? ev.latest_price : "—"}
                              </span>
                            </div>
                            {ev.bars_elapsed > 0 && (
                              <div className="text-[10px] text-slate-500">
                                后续 {ev.bars_elapsed} 根
                                {ev.max_up_pct != null && ev.max_down_pct != null
                                  ? ` · 波动 ${formatSignedPct(ev.max_down_pct, 1)}~${formatSignedPct(ev.max_up_pct, 1)}`
                                  : ""}
                              </div>
                            )}
                          </td>
                          <td className="px-3 py-2.5 text-right whitespace-nowrap font-mono-num text-[11px]">
                            {ev.latest_return_pct != null ? (
                              <>
                                <div
                                  className={`font-semibold ${
                                    ev.latest_return_pct >= 0 ? "text-rose-400" : "text-emerald-400"
                                  }`}
                                >
                                  {formatSignedPct(ev.latest_return_pct)}
                                </div>
                                {ev.directional_return_pct != null && (
                                  <div className="text-[10px] text-slate-400">
                                    方向 {formatSignedPct(ev.directional_return_pct)}
                                    {ev.t1d_return_pct != null ? ` · T+1d ${formatSignedPct(ev.t1d_return_pct, 1)}` : ""}
                                  </div>
                                )}
                              </>
                            ) : (
                              <span className="text-slate-500">—</span>
                            )}
                          </td>
                          <td className="px-3 py-2.5 text-center whitespace-nowrap">
                            {ev.status === "HIT" ? (
                              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/35">
                                <CheckCircle2 className="w-3 h-3" /> 命中
                              </span>
                            ) : ev.status === "MISS" ? (
                              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-rose-500/15 text-rose-300 border border-rose-500/35">
                                <XCircle className="w-3 h-3" /> 未命中
                              </span>
                            ) : ev.status === "NEUTRAL" ? (
                              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-700/50 text-slate-300 border border-slate-600/50">
                                中性观望
                              </span>
                            ) : (
                              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-500/10 text-amber-300 border border-amber-500/30">
                                <Clock className="w-3 h-3" /> 待新K线
                              </span>
                            )}
                          </td>
                          <td className="px-3 py-2.5 whitespace-nowrap text-[11px]">
                            <div className="text-cyan-300">
                              {(strategyNameMap[item.recommended_strategy] ?? item.recommended_strategy) || "—"}
                            </div>
                            {item.backtest_top_strategy && (
                              <div className="text-[10px] text-slate-500 font-mono-num">
                                实测最优: {strategyNameMap[item.backtest_top_strategy] ?? item.backtest_top_strategy}
                                {item.backtest_best_return_pct != null
                                  ? ` (${formatSignedPct(item.backtest_best_return_pct, 1)})`
                                  : ""}
                              </div>
                            )}
                          </td>
                          <td className="px-3 py-2.5 text-right whitespace-nowrap">
                            <button
                              type="button"
                              onClick={() =>
                                onOpenInWorkbench({
                                  symbol: item.symbol,
                                  period: (item.period as Period) || "5m",
                                  strategyType: item.recommended_strategy || undefined,
                                })
                              }
                              className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2 py-1 text-[11px] text-slate-300 hover:text-cyan-300 hover:border-cyan-500/40 transition cursor-pointer"
                            >
                              回测
                              <ArrowUpRight className="w-3 h-3" />
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>
        </>
      )}
    </div>
  );
}
