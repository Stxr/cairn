import { useCallback, useEffect, useMemo, useState } from "react";
import * as echarts from "echarts";
import {
  Activity,
  BookOpen,
  CalendarDays,
  Clock,
  ExternalLink,
  Loader2,
  Newspaper,
  Radio,
  RefreshCw,
  Search,
  Star,
  X,
} from "lucide-react";
import { api, formatIsoShort, safeExternalUrl } from "../lib/api";
import { navigateToTab } from "../lib/router";
import type {
  Jin10CalendarResponse,
  Jin10FlashItem,
  Jin10KlineResponse,
  Jin10NewsDetailResponse,
  Jin10NewsItem,
  Jin10QuoteItem,
  Jin10StatusResponse,
} from "../types/api";
import { EChartBox } from "./charts/EChartBox";
import { Alert } from "./ui/Alert";
import { toast } from "./ui/Toast";

const HOT_KEYWORDS = ["黄金", "原油", "美联储", "日元", "通胀", "非农", "日本央行", "欧佩克"];

function affectBadgeClass(txt: string): string {
  if (txt.includes("利多")) return "bg-emerald-500/15 text-emerald-300 border-emerald-500/35";
  if (txt.includes("利空")) return "bg-rose-500/15 text-rose-300 border-rose-500/35";
  if (txt.includes("未公布")) return "bg-amber-500/10 text-amber-300 border-amber-500/30";
  return "bg-slate-800/80 text-slate-300 border-slate-700";
}

function formatUnixHm(tsSec: number): string {
  const d = new Date(tsSec * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

export function Jin10IntelPanel({ mode }: { mode: "feed" | "calendar" }) {
  const [status, setStatus] = useState<Jin10StatusResponse | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);

  // Feed mode state
  const [feedSubTab, setFeedSubTab] = useState<"flash" | "news">("flash");
  const [keywordInput, setKeywordInput] = useState("");
  const [activeKeyword, setActiveKeyword] = useState("");

  const [flashes, setFlashes] = useState<Jin10FlashItem[]>([]);
  const [flashCursor, setFlashCursor] = useState("");
  const [flashHasMore, setFlashHasMore] = useState(false);
  const [flashLoading, setFlashLoading] = useState(false);

  const [newsItems, setNewsItems] = useState<Jin10NewsItem[]>([]);
  const [newsCursor, setNewsCursor] = useState("");
  const [newsHasMore, setNewsHasMore] = useState(false);
  const [newsLoading, setNewsLoading] = useState(false);

  const [articleDetail, setArticleDetail] = useState<Jin10NewsDetailResponse | null>(null);
  const [articleLoading, setArticleLoading] = useState(false);

  // Compact macro quotes strip & expandable 1m kline
  const [quotes, setQuotes] = useState<Jin10QuoteItem[]>([]);
  const [quotesLoading, setQuotesLoading] = useState(false);
  const [selectedQuoteCode, setSelectedQuoteCode] = useState<string | null>(null);
  const [kline, setKline] = useState<Jin10KlineResponse | null>(null);
  const [klineLoading, setKlineLoading] = useState(false);

  // Calendar mode state
  const [calendar, setCalendar] = useState<Jin10CalendarResponse | null>(null);
  const [calLoading, setCalLoading] = useState(false);
  const [calMinStar, setCalMinStar] = useState<number>(3);
  const [calDate, setCalDate] = useState<string>("");
  const [calUpcomingOnly, setCalUpcomingOnly] = useState<boolean>(false);
  const [calKeyword, setCalKeyword] = useState<string>("");

  const [error, setError] = useState<string | null>(null);

  const refreshStatus = useCallback(async () => {
    try {
      const st = await api.getJin10Status();
      setStatus(st);
      return st;
    } catch {
      return null;
    } finally {
      setStatusLoading(false);
    }
  }, []);

  const loadQuotes = useCallback(async (forceRefresh = false) => {
    setQuotesLoading(true);
    try {
      const res = await api.getJin10Quotes(undefined, forceRefresh);
      setQuotes(res.items);
    } catch {
      // non-blocking macro strip
    } finally {
      setQuotesLoading(false);
    }
  }, []);

  const loadKline = useCallback(async (code: string, forceRefresh = false) => {
    setSelectedQuoteCode(code);
    setKlineLoading(true);
    try {
      const res = await api.getJin10Kline({ code, count: 100, forceRefresh });
      setKline(res);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `拉取 ${code} 1m K 线失败`);
    } finally {
      setKlineLoading(false);
    }
  }, []);

  const loadFlashes = useCallback(
    async (opts?: { keyword?: string; cursor?: string; append?: boolean; forceRefresh?: boolean }) => {
      setFlashLoading(true);
      setError(null);
      try {
        const res = await api.getJin10Flash({
          keyword: opts?.keyword || undefined,
          cursor: opts?.cursor || undefined,
          forceRefresh: opts?.forceRefresh,
        });
        setFlashes((prev) => (opts?.append ? [...prev, ...res.items] : res.items));
        setFlashCursor(res.next_cursor || "");
        setFlashHasMore(Boolean(res.has_more));
        void refreshStatus();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setFlashLoading(false);
      }
    },
    [refreshStatus]
  );

  const loadNews = useCallback(
    async (opts?: { keyword?: string; cursor?: string; append?: boolean; forceRefresh?: boolean }) => {
      setNewsLoading(true);
      setError(null);
      try {
        const res = await api.getJin10News({
          keyword: opts?.keyword || undefined,
          cursor: opts?.cursor || undefined,
          forceRefresh: opts?.forceRefresh,
        });
        setNewsItems((prev) => (opts?.append ? [...prev, ...res.items] : res.items));
        setNewsCursor(res.next_cursor || "");
        setNewsHasMore(Boolean(res.has_more));
        void refreshStatus();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setNewsLoading(false);
      }
    },
    [refreshStatus]
  );

  const loadArticle = useCallback(
    async (id: string) => {
      setArticleLoading(true);
      try {
        const res = await api.getJin10NewsDetail(id);
        setArticleDetail(res);
        void refreshStatus();
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "加载文章正文失败");
      } finally {
        setArticleLoading(false);
      }
    },
    [refreshStatus]
  );

  const loadCalendar = useCallback(
    async (opts?: {
      minStar?: number;
      date?: string;
      keyword?: string;
      upcomingOnly?: boolean;
      forceRefresh?: boolean;
    }) => {
      setCalLoading(true);
      setError(null);
      try {
        const res = await api.getJin10Calendar({
          minStar: opts?.minStar ?? calMinStar,
          date: opts?.date !== undefined ? opts.date : calDate,
          keyword: opts?.keyword !== undefined ? opts.keyword : calKeyword,
          upcomingOnly: opts?.upcomingOnly !== undefined ? opts.upcomingOnly : calUpcomingOnly,
          forceRefresh: opts?.forceRefresh,
        });
        setCalendar(res);
        void refreshStatus();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setCalLoading(false);
      }
    },
    [calMinStar, calDate, calKeyword, calUpcomingOnly, refreshStatus]
  );

  useEffect(() => {
    let mounted = true;
    void refreshStatus().then((st) => {
      if (!mounted || !st?.ready) return;
      if (mode === "feed") {
        void loadQuotes(false);
        void loadFlashes({ keyword: "" });
        void loadNews({ keyword: "" });
      } else {
        void loadCalendar();
      }
    });
    return () => {
      mounted = false;
    };
  }, [mode]);

  const handleApplyKeyword = (kw: string) => {
    const clean = kw.trim();
    setKeywordInput(clean);
    setActiveKeyword(clean);
    if (feedSubTab === "flash") {
      void loadFlashes({ keyword: clean });
    } else {
      void loadNews({ keyword: clean });
    }
  };

  const klineChartOption = useMemo<echarts.EChartsOption | null>(() => {
    if (!kline || !kline.klines.length) return null;
    const times = kline.klines.map((b) => formatUnixHm(b.time));
    const closes = kline.klines.map((b) => b.close);
    const first = closes[0] ?? 0;
    const last = closes[closes.length - 1] ?? 0;
    const isUp = last >= first;
    const stroke = isUp ? "#34d399" : "#fb7185";
    return {
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        backgroundColor: "#0f172a",
        borderColor: "#334155",
        textStyle: { color: "#e2e8f0", fontSize: 11 },
      },
      grid: { left: 56, right: 20, top: 18, bottom: 26 },
      xAxis: {
        type: "category",
        data: times,
        axisLine: { lineStyle: { color: "#1e293b" } },
        axisLabel: { color: "#94a3b8", fontSize: 10 },
      },
      yAxis: {
        type: "value",
        scale: true,
        splitLine: { lineStyle: { color: "#1e293b", type: "dashed" } },
        axisLabel: { color: "#94a3b8", fontSize: 10 },
      },
      series: [
        {
          name: kline.name || kline.code,
          type: "line",
          data: closes,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1.8, color: stroke },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: isUp ? "rgba(52,211,153,0.22)" : "rgba(251,113,133,0.22)" },
              { offset: 1, color: "rgba(15,23,42,0.0)" },
            ]),
          },
        },
      ],
    };
  }, [kline]);

  if (statusLoading) {
    return (
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-8 flex items-center justify-center gap-2 text-xs text-slate-400">
        <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
        正在检测金十数据 MCP 状态…
      </div>
    );
  }

  if (status && !status.ready) {
    return (
      <div className="rounded-xl border border-amber-500/30 bg-[#0d1424] p-6 space-y-3">
        <div className="flex items-center gap-2 text-amber-300 font-semibold text-sm">
          <Radio className="w-4 h-4" />
          金十数据 MCP 尚未启用或未配置 Bearer Token
        </div>
        <p className="text-xs text-slate-400 leading-relaxed">
          接入金十数据 MCP 后，可在本页浏览 7×24 实时快讯、深度财经文章、本周全球高星级财经日历、黄金/原油/外汇实时快照与 1 分钟线，并自动为「AI 深度研判」注入宏观催化上下文。
        </p>
        <button
          type="button"
          onClick={() => navigateToTab("system")}
          className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3.5 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 transition cursor-pointer"
        >
          前往「连接与体检」配置 Token
        </button>
      </div>
    );
  }

  if (mode === "calendar") {
    const items = calendar?.items ?? [];
    return (
      <div className="space-y-4">
        {/* Header & Filters */}
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-amber-500/15 text-amber-300 border border-amber-500/30">
                <CalendarDays className="w-4 h-4" />
              </span>
              <div>
                <h2 className="text-sm font-semibold text-slate-100">金十本周全球财经日历</h2>
                <p className="text-[11px] text-slate-500">
                  本周共 {calendar?.total_week_count ?? 0} 条指标 · 3★+ 重要数据 {calendar?.high_impact_count ?? 0} 条 · 待公布重要数据 {calendar?.upcoming_high_impact_count ?? 0} 条
                  {status ? ` · 今日总调用 ${status.total_calls_today}` : ""}
                </p>
              </div>
            </div>

            <button
              type="button"
              disabled={calLoading}
              onClick={() => void loadCalendar({ forceRefresh: true })}
              className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/25 disabled:opacity-50 transition cursor-pointer"
            >
              {calLoading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
              刷新本周日历
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2 pt-1 border-t border-slate-800/70">
            {/* Star filter */}
            <div className="inline-flex rounded-lg bg-slate-900/90 p-0.5 border border-slate-800">
              {[
                { v: 1, label: "全部" },
                { v: 2, label: "2★+" },
                { v: 3, label: "3★+ 重要" },
                { v: 4, label: "4★+ 重磅" },
              ].map((opt) => (
                <button
                  key={opt.v}
                  type="button"
                  onClick={() => {
                    setCalMinStar(opt.v);
                    void loadCalendar({ minStar: opt.v });
                  }}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition cursor-pointer ${
                    calMinStar === opt.v
                      ? "bg-amber-500/20 text-amber-200 border border-amber-500/35"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            {/* Date filter chips */}
            <div className="flex flex-wrap items-center gap-1">
              <button
                type="button"
                onClick={() => {
                  setCalDate("");
                  void loadCalendar({ date: "" });
                }}
                className={`px-2 py-1 rounded-md text-[11px] font-mono-num border transition cursor-pointer ${
                  calDate === ""
                    ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/40"
                    : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                }`}
              >
                全周
              </button>
              {(calendar?.dates ?? []).map((d) => (
                <button
                  key={d}
                  type="button"
                  onClick={() => {
                    setCalDate(d);
                    void loadCalendar({ date: d });
                  }}
                  className={`px-2 py-1 rounded-md text-[11px] font-mono-num border transition cursor-pointer ${
                    calDate === d
                      ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/40"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                  }`}
                >
                  {d.slice(5)}
                </button>
              ))}
            </div>

            {/* Upcoming only */}
            <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-300 cursor-pointer ml-auto">
              <input
                type="checkbox"
                checked={calUpcomingOnly}
                onChange={(e) => {
                  const next = e.target.checked;
                  setCalUpcomingOnly(next);
                  void loadCalendar({ upcomingOnly: next });
                }}
                className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-900 accent-cyan-400"
              />
              仅看待公布
            </label>

            {/* Keyword filter */}
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                value={calKeyword}
                onChange={(e) => {
                  const val = e.target.value;
                  setCalKeyword(val);
                  void loadCalendar({ keyword: val });
                }}
                placeholder="筛选国家/指标如 美国 / PMI"
                className="w-48 rounded-lg border border-slate-700/80 bg-slate-900/90 pl-8 pr-2.5 py-1 text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
              />
            </div>
          </div>
        </div>

        {error && <Alert tone="error">{error}</Alert>}

        {/* Calendar table */}
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-slate-800 bg-slate-900/70 text-slate-400 text-[11px]">
                  <th className="text-left px-3 py-2.5 font-medium">公布时间 (CST)</th>
                  <th className="text-center px-2 py-2.5 font-medium">重要度</th>
                  <th className="text-left px-3 py-2.5 font-medium">指标标题</th>
                  <th className="text-right px-3 py-2.5 font-medium">前值</th>
                  <th className="text-right px-3 py-2.5 font-medium">预期</th>
                  <th className="text-right px-3 py-2.5 font-medium">公布值</th>
                  <th className="text-right px-3 py-2.5 font-medium">修正</th>
                  <th className="text-center px-3 py-2.5 font-medium">影响</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {items.length === 0 ? (
                  <tr>
                    <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                      {calLoading ? "正在加载本周财经日历…" : "当前筛选条件下暂无财经日历条目"}
                    </td>
                  </tr>
                ) : (
                  items.map((it, idx) => (
                    <tr
                      key={`${it.pub_time}-${it.title}-${idx}`}
                      className="hover:bg-slate-800/35 transition"
                    >
                      <td className="px-3 py-2 font-mono-num text-slate-300 whitespace-nowrap">
                        {it.pub_time}
                      </td>
                      <td className="px-2 py-2 text-center whitespace-nowrap">
                        <span className="inline-flex items-center gap-0.5 text-amber-400">
                          {Array.from({ length: Math.min(5, Math.max(1, it.star)) }).map((_, i) => (
                            <Star key={i} className="w-3 h-3 fill-amber-400 text-amber-400" />
                          ))}
                        </span>
                      </td>
                      <td className="px-3 py-2 text-slate-100 font-medium">{it.title}</td>
                      <td className="px-3 py-2 text-right font-mono-num text-slate-400">
                        {it.previous ?? "—"}
                      </td>
                      <td className="px-3 py-2 text-right font-mono-num text-slate-300">
                        {it.consensus ?? "—"}
                      </td>
                      <td className="px-3 py-2 text-right font-mono-num font-semibold text-cyan-200">
                        {it.actual ?? <span className="text-slate-500 font-normal">待公布</span>}
                      </td>
                      <td className="px-3 py-2 text-right font-mono-num text-slate-500">
                        {it.revised ?? "—"}
                      </td>
                      <td className="px-3 py-2 text-center whitespace-nowrap">
                        <span
                          className={`inline-flex px-2 py-0.5 rounded-full text-[10px] border ${affectBadgeClass(
                            it.affect_txt
                          )}`}
                        >
                          {it.affect_txt || "—"}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    );
  }

  // FEED MODE: Macro Quotes Strip + 7x24 Flash Wire + Deep News Articles
  return (
    <div className="space-y-4">
      {/* Compact Jin10 Real-Time Macro Quotes Strip */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-3.5 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Activity className="w-4 h-4 text-cyan-400" />
            <span className="text-xs font-semibold text-slate-200">金十跨市场实时风偏锚（点击展开 1m 走势）</span>
          </div>
          <div className="flex items-center gap-2">
            {status && (
              <span className="text-[11px] font-mono-num text-slate-500">
                今日配额已用 {status.total_calls_today} · 上限 {status.daily_budget_per_tool}/工具
              </span>
            )}
            <button
              type="button"
              disabled={quotesLoading}
              onClick={() => void loadQuotes(true)}
              className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900/80 px-2 py-1 text-[11px] text-slate-300 hover:text-cyan-200 transition cursor-pointer"
            >
              {quotesLoading ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
              刷新报价
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2">
          {quotes.map((q) => {
            const pct = q.ups_percent ?? 0;
            const isUp = pct >= 0;
            const selected = selectedQuoteCode === q.code;
            return (
              <button
                key={q.code}
                type="button"
                onClick={() => {
                  if (selected) {
                    setSelectedQuoteCode(null);
                    setKline(null);
                  } else {
                    void loadKline(q.code);
                  }
                }}
                className={`rounded-lg border px-2.5 py-2 text-left transition cursor-pointer ${
                  selected
                    ? "bg-cyan-500/15 border-cyan-500/50"
                    : "bg-slate-900/75 border-slate-800 hover:border-slate-700"
                }`}
              >
                <div className="flex items-center justify-between gap-1">
                  <span className="text-[10px] font-mono-num text-slate-400">{q.code}</span>
                  <span
                    className={`text-[10px] font-mono-num font-semibold ${
                      isUp ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {pct >= 0 ? "+" : ""}
                    {pct.toFixed(2)}%
                  </span>
                </div>
                <div className="text-[11px] text-slate-200 truncate mt-0.5">{q.name}</div>
                <div className="text-xs font-mono-num font-bold text-slate-100 mt-0.5">
                  {q.close ?? "—"}
                </div>
              </button>
            );
          })}
        </div>

        {selectedQuoteCode && (
          <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 space-y-2">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-slate-200">
                {kline?.name || selectedQuoteCode} ({selectedQuoteCode}) · 最近 {kline?.klines.length ?? 0} 根 1m 分钟线
              </div>
              <button
                type="button"
                onClick={() => {
                  setSelectedQuoteCode(null);
                  setKline(null);
                }}
                className="text-slate-400 hover:text-slate-200 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            {klineLoading ? (
              <div className="h-44 flex items-center justify-center text-xs text-slate-400 gap-2">
                <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                正在加载分钟线…
              </div>
            ) : klineChartOption ? (
              <EChartBox option={klineChartOption} height={180} />
            ) : (
              <div className="h-24 flex items-center justify-center text-xs text-slate-500">
                最近 24 小时暂无分钟 K 线数据
              </div>
            )}
          </div>
        )}
      </div>

      {/* Controls: Flash vs Deep News + Keyword Search */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="inline-flex rounded-lg bg-slate-900/90 p-1 border border-slate-800">
            <button
              type="button"
              onClick={() => {
                setFeedSubTab("flash");
                if (flashes.length === 0) void loadFlashes({ keyword: activeKeyword });
              }}
              className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-md text-xs font-semibold transition cursor-pointer ${
                feedSubTab === "flash"
                  ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Radio className="w-3.5 h-3.5" />
              7×24 实时快讯 ({flashes.length})
            </button>
            <button
              type="button"
              onClick={() => {
                setFeedSubTab("news");
                if (newsItems.length === 0) void loadNews({ keyword: activeKeyword });
              }}
              className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-md text-xs font-semibold transition cursor-pointer ${
                feedSubTab === "news"
                  ? "bg-slate-800 text-cyan-300 ring-1 ring-cyan-500/25"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Newspaper className="w-3.5 h-3.5" />
              深度资讯文章 ({newsItems.length})
            </button>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              handleApplyKeyword(keywordInput);
            }}
            className="flex items-center gap-2"
          >
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                value={keywordInput}
                onChange={(e) => setKeywordInput(e.target.value)}
                placeholder="输入关键词如 黄金 / 美联储"
                className="w-52 rounded-lg border border-slate-700/80 bg-slate-900/90 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-cyan-400 focus:outline-none"
              />
            </div>
            <button
              type="submit"
              className="rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 transition cursor-pointer"
            >
              搜索
            </button>
            {activeKeyword && (
              <button
                type="button"
                onClick={() => handleApplyKeyword("")}
                className="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-400 hover:text-slate-200 cursor-pointer"
              >
                重置
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                feedSubTab === "flash"
                  ? void loadFlashes({ keyword: activeKeyword, forceRefresh: true })
                  : void loadNews({ keyword: activeKeyword, forceRefresh: true })
              }
              className="rounded-lg border border-slate-700 bg-slate-900/80 p-1.5 text-slate-300 hover:text-cyan-200 cursor-pointer"
              title="强制刷新"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${flashLoading || newsLoading ? "animate-spin" : ""}`} />
            </button>
          </form>
        </div>

        {/* Hot keyword chips */}
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-slate-500 mr-1">快捷主题:</span>
          {HOT_KEYWORDS.map((kw) => (
            <button
              key={kw}
              type="button"
              onClick={() => handleApplyKeyword(activeKeyword === kw ? "" : kw)}
              className={`px-2 py-0.5 rounded-md text-[11px] border transition cursor-pointer ${
                activeKeyword === kw
                  ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/40"
                  : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
              }`}
            >
              {kw}
            </button>
          ))}
        </div>
      </div>

      {error && <Alert tone="error">{error}</Alert>}

      {/* Feed Content */}
      {feedSubTab === "flash" ? (
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] divide-y divide-slate-800/70">
          {flashes.length === 0 ? (
            <div className="p-8 text-center text-xs text-slate-500">
              {flashLoading ? "正在拉取金十实时快讯…" : "暂无快讯数据"}
            </div>
          ) : (
            flashes.map((item, idx) => {
              const extUrl = safeExternalUrl(item.url);
              return (
                <div key={`${item.time}-${idx}`} className="p-3.5 hover:bg-slate-800/25 transition flex items-start gap-3">
                  <div className="shrink-0 flex items-center gap-1 text-[11px] font-mono-num text-cyan-300/90 w-32 pt-0.5">
                    <Clock className="w-3 h-3 text-slate-500" />
                    {formatIsoShort(item.time)}
                  </div>
                  <div className="flex-1 min-w-0 space-y-1">
                    {item.title && (
                      <div className="text-xs font-semibold text-slate-100">{item.title}</div>
                    )}
                    <p className="text-xs text-slate-300 leading-relaxed whitespace-pre-wrap">
                      {item.content}
                    </p>
                  </div>
                  {extUrl && (
                    <a
                      href={extUrl}
                      target="_blank"
                      rel="noreferrer"
                      className="shrink-0 text-slate-500 hover:text-cyan-300 p-1"
                      title="打开金十原文"
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                    </a>
                  )}
                </div>
              );
            })
          )}
          {flashHasMore && !activeKeyword && (
            <div className="p-3 text-center">
              <button
                type="button"
                disabled={flashLoading}
                onClick={() => void loadFlashes({ cursor: flashCursor, append: true })}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-4 py-1.5 text-xs text-slate-200 hover:border-cyan-500/40 hover:text-cyan-200 disabled:opacity-50 cursor-pointer"
              >
                {flashLoading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                加载更多历史快讯
              </button>
            </div>
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          <div className="lg:col-span-6 rounded-xl border border-slate-800/80 bg-[#0d1424] divide-y divide-slate-800/70">
            {newsItems.length === 0 ? (
              <div className="p-8 text-center text-xs text-slate-500">
                {newsLoading ? "正在拉取金十深度文章…" : "暂无文章数据"}
              </div>
            ) : (
              newsItems.map((art) => {
                const selected = articleDetail?.id === art.id;
                return (
                  <button
                    key={art.id}
                    type="button"
                    onClick={() => void loadArticle(art.id)}
                    className={`w-full text-left p-3.5 transition cursor-pointer ${
                      selected ? "bg-cyan-500/10" : "hover:bg-slate-800/30"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 text-[11px] text-slate-500 font-mono-num">
                      <span>{formatIsoShort(art.time)}</span>
                      <span>ID #{art.id}</span>
                    </div>
                    <div className="text-xs font-semibold text-slate-100 mt-1">{art.title}</div>
                    {art.introduction && (
                      <p className="text-[11px] text-slate-400 mt-1 line-clamp-2 leading-relaxed">
                        {art.introduction}
                      </p>
                    )}
                  </button>
                );
              })
            )}
            {newsHasMore && (
              <div className="p-3 text-center">
                <button
                  type="button"
                  disabled={newsLoading}
                  onClick={() =>
                    void loadNews({ keyword: activeKeyword, cursor: newsCursor, append: true })
                  }
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-4 py-1.5 text-xs text-slate-200 hover:border-cyan-500/40 hover:text-cyan-200 disabled:opacity-50 cursor-pointer"
                >
                  {newsLoading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  加载更多文章
                </button>
              </div>
            )}
          </div>

          <div className="lg:col-span-6 rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 min-h-[360px]">
            {articleLoading ? (
              <div className="h-full flex items-center justify-center gap-2 text-xs text-slate-400">
                <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                正在读取完整正文…
              </div>
            ) : articleDetail ? (
              <div className="space-y-3">
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <h3 className="text-sm font-bold text-slate-100 leading-snug">
                      {articleDetail.title}
                    </h3>
                    <div className="text-[11px] text-slate-500 font-mono-num mt-1">
                      {formatIsoShort(articleDetail.time)} · ID #{articleDetail.id}
                    </div>
                  </div>
                  {safeExternalUrl(articleDetail.url) && (
                    <a
                      href={safeExternalUrl(articleDetail.url)!}
                      target="_blank"
                      rel="noreferrer"
                      className="shrink-0 inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2.5 py-1 text-[11px] text-cyan-300 hover:border-cyan-500/40"
                    >
                      原文 <ExternalLink className="w-3 h-3" />
                    </a>
                  )}
                </div>
                {articleDetail.introduction && (
                  <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2 text-xs text-slate-300 leading-relaxed">
                    {articleDetail.introduction}
                  </div>
                )}
                <div className="text-xs text-slate-200 leading-relaxed whitespace-pre-wrap max-h-[540px] overflow-y-auto pr-1">
                  {articleDetail.content}
                </div>
              </div>
            ) : (
              <div className="h-full flex flex-col items-center justify-center gap-2 text-xs text-slate-500">
                <BookOpen className="w-6 h-6 text-slate-600" />
                点击左侧任意文章标题，读取完整深度正文
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
