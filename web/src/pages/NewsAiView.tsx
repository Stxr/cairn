import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  ExternalLink,
  Flame,
  Loader2,
  MessageSquare,
  Newspaper,
  RefreshCw,
  Share2,
  ShieldAlert,
  Sparkles,
  ThumbsUp,
  TrendingUp,
} from "lucide-react";
import { Select } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import {
  api,
  cleanLongbridgeText,
  formatIsoShort,
  marketBadgeStyle,
  safeExternalUrl,
} from "../lib/api";
import type {
  AiAnalysisResponse,
  AiStatus,
  CacheItem,
  Period,
  StrategyMeta,
  SymbolIntelResponse,
  UniverseSymbolItem,
  WorkbenchPreset,
} from "../types/api";

interface NewsAiViewProps {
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
  if (verdict === "BULLISH") return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
  if (verdict === "CAUTIOUSLY_BULLISH") return "bg-teal-500/15 text-teal-300 border-teal-500/35";
  if (verdict === "BEARISH") return "bg-rose-500/20 text-rose-300 border-rose-500/40";
  if (verdict === "CAUTIOUSLY_BEARISH") return "bg-orange-500/15 text-orange-300 border-orange-500/35";
  return "bg-slate-700/40 text-slate-200 border-slate-600/50";
}

function tempBarColor(temp: number): string {
  if (temp >= 75) return "bg-rose-400";
  if (temp >= 55) return "bg-amber-400";
  if (temp >= 35) return "bg-cyan-400";
  return "bg-emerald-400";
}

export function NewsAiView({
  cacheItems,
  universeSymbols,
  symbolNames,
  strategies,
  aiStatus,
  onOpenInWorkbench,
  onResolveSymbolName,
  onAiConfigSaved,
}: NewsAiViewProps) {
  const [symbol, setSymbol] = useState<string>(
    () => universeSymbols[0]?.symbol ?? cacheItems[0]?.symbol ?? "700.HK"
  );
  const [feedTab, setFeedTab] = useState<"news" | "topics">("news");
  const [intel, setIntel] = useState<SymbolIntelResponse | null>(null);
  const [intelLoading, setIntelLoading] = useState(false);
  const [intelError, setIntelError] = useState<string | null>(null);

  const [aiPeriod, setAiPeriod] = useState<Period>("5m");
  const [aiModel, setAiModel] = useState<string>(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState<string>(aiStatus?.thinking_level ?? "medium");
  const [savingDefault, setSavingDefault] = useState(false);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const [analysis, setAnalysis] = useState<AiAnalysisResponse | null>(null);
  const [aiLoading, setAiLoading] = useState(false);
  const [aiError, setAiError] = useState<string | null>(null);

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  const handleSaveDefaultModel = async () => {
    if (!aiModel.trim()) return;
    setSavingDefault(true);
    setSavedNotice(null);
    try {
      const updated = await api.updateAiConfig({ model: aiModel.trim(), thinking_level: aiThinking });
      setSavedNotice(`已设为三端默认：${updated.model} (${updated.thinking_level})`);
      onAiConfigSaved?.();
    } catch (err) {
      setAiError(err instanceof Error ? err.message : String(err));
    } finally {
      setSavingDefault(false);
    }
  };

  const quickSymbols = useMemo(() => {
    const map = new Map<string, { symbol: string; name: string }>();
    for (const u of universeSymbols) {
      map.set(u.symbol, { symbol: u.symbol, name: u.name });
    }
    for (const c of cacheItems) {
      if (!map.has(c.symbol)) {
        map.set(c.symbol, { symbol: c.symbol, name: c.name });
      }
    }
    if (map.size === 0) {
      map.set("700.HK", { symbol: "700.HK", name: "腾讯控股" });
      map.set("AAPL.US", { symbol: "AAPL.US", name: "Apple Inc." });
      map.set("600519.SH", { symbol: "600519.SH", name: "贵州茅台" });
    }
    return Array.from(map.values());
  }, [cacheItems, universeSymbols]);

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
      } catch (err) {
        setIntelError(err instanceof Error ? err.message : String(err));
      } finally {
        setIntelLoading(false);
      }
    },
    [symbol]
  );

  useEffect(() => {
    void fetchIntel(symbol, false);
  }, []);

  const handleRunAiAnalysis = async () => {
    const sym = symbol.trim().toUpperCase();
    if (!sym) return;
    setAiLoading(true);
    setAiError(null);
    try {
      const res = await api.analyzeWithAi({
        symbol: sym,
        period: aiPeriod,
        days: aiPeriod === "day" ? 90 : 7,
        auto_sync: true,
        model: aiModel || null,
        thinking_level: aiThinking || null,
      });
      setAnalysis(res);
    } catch (err) {
      setAiError(err instanceof Error ? err.message : String(err));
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

        <div className="flex flex-wrap items-center gap-1.5">
          {quickSymbols.slice(0, 6).map((item) => (
            <button
              key={item.symbol}
              type="button"
              onClick={() => {
                setSymbol(item.symbol);
                void fetchIntel(item.symbol, false);
              }}
              className={`px-2 py-1 rounded-md text-[11px] font-mono-num border transition cursor-pointer ${
                symbol === item.symbol
                  ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/40"
                  : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
              }`}
            >
              {item.symbol}
              {item.name ? <span className="ml-1 font-sans text-[10px] opacity-75">{item.name}</span> : null}
            </button>
          ))}
        </div>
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
            <div className="m-4 flex items-start gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-200">
              <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
              <span>{intelError}</span>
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
            <span className="px-2 py-0.5 rounded-full text-[10px] font-mono-num bg-indigo-500/15 text-indigo-300 border border-indigo-500/30">
              {symbol}
              {symbolNames?.[symbol.trim().toUpperCase()] ? (
                <span className="ml-1 font-sans text-indigo-200/80">
                  {symbolNames[symbol.trim().toUpperCase()]}
                </span>
              ) : null}
            </span>
          </div>

          <div className="grid grid-cols-3 gap-2">
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">分析模型</label>
              <Select
                value={aiModel}
                options={(aiStatus?.available_models ?? ["gemini-4-neon"]).map((m) => ({ value: m, label: m }))}
                onChange={setAiModel}
                buttonClassName="px-2.5 py-1.5 font-mono-num"
                ariaLabel="分析模型"
              />
            </div>
            <div>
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
            <div>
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
              {savedNotice ? <span className="text-emerald-400">{savedNotice}</span> : "修改后可一键保存为 Web / CLI / 飞书全局默认"}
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

          {aiError && (
            <div className="flex items-start gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
              <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
              <span>{aiError}</span>
            </div>
          )}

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
                    <strong className={analysis.sentiment_score >= 0 ? "text-emerald-400" : "text-rose-400"}>
                      {analysis.sentiment_score >= 0 ? "+" : ""}
                      {analysis.sentiment_score.toFixed(2)}
                    </strong>
                  </span>
                </div>
                <div className="text-sm font-semibold text-slate-100 leading-snug">{analysis.headline}</div>
                <div className="text-[10px] text-slate-500 font-mono-num">
                  {analysis.provider_label} · {analysis.model}
                  {analysis.thinking_level ? ` (${analysis.thinking_level})` : ""} · 融合 {analysis.news_used} 条资讯 / {analysis.topics_used} 条讨论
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
                              ? "bg-emerald-500/15 text-emerald-300"
                              : c.impact === "NEGATIVE"
                              ? "bg-rose-500/15 text-rose-300"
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
              <div className="rounded-xl border border-cyan-500/30 bg-cyan-500/10 p-3 flex items-center justify-between gap-3">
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
            </div>
          ) : (
            <div className="rounded-lg border border-dashed border-slate-800 bg-slate-900/30 p-8 text-center space-y-1.5">
              <p className="text-xs font-medium text-slate-300">
                点击上方按钮，自动结合 {symbol} 的本地/实时 K 线量价特征与长桥资讯生成深度研判
              </p>
              <p className="text-[11px] text-slate-500">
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
    </div>
  );
}
