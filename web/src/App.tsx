import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  CandlestickChart,
  Check,
  ChevronLeft,
  ChevronRight,
  Database,
  Globe,
  Grid3X3,
  Layers,
  LineChart,
  Link2,
  Menu,
  Radio,
  RefreshCw,
  Share2,
  Shield,
  Sparkles,
  Stethoscope,
  Trophy,
  Wallet,
  X,
} from "lucide-react";
import { AuthConnectModal } from "./components/AuthConnectModal";
import { ToastViewport, toast } from "./components/ui/Toast";
import { usePersistedState } from "./hooks/usePersistedState";
import { api, setAuthRequiredHandler } from "./lib/api";
import {
  type QueryRecord,
  getTabHref,
  isModifiedClick,
  navigateDeepLink,
  navigateToTab,
  setRouteDocumentTitle,
  useRoute,
} from "./lib/router";
import { BacktestWorkbench } from "./pages/BacktestWorkbench";
import { CacheQuotaView } from "./pages/CacheQuotaView";
import { GlobalMarketsView } from "./pages/GlobalMarketsView";
import { GridOptimizer } from "./pages/GridOptimizer";
import { LiveMonitorView } from "./pages/LiveMonitorView";
import { MarketResearchView } from "./pages/MarketResearchView";
import { NewsAiView } from "./pages/NewsAiView";
import { OpsCenterView } from "./pages/OpsCenterView";
import { PaperTradingView } from "./pages/PaperTradingView";
import { PortfolioBacktestView } from "./pages/PortfolioBacktestView";
import { StrategyCompareView } from "./pages/StrategyCompareView";
import { SystemConnectView } from "./pages/SystemConnectView";
import type {
  AuthStatus,
  CacheResponse,
  OverviewResponse,
  Period,
  QuotaResponse,
  StrategiesResponse,
  TabId,
  WorkbenchPreset,
} from "./types/api";

interface NavItem {
  id: TabId;
  label: string;
  desc: string;
  icon: typeof CandlestickChart;
}

interface NavGroup {
  title: string;
  items: NavItem[];
}

const NAV_GROUPS: NavGroup[] = [
  {
    title: "行情与投研",
    items: [
      {
        id: "global",
        label: "全球市场行情",
        desc: "A股/港股/美股/欧亚股指、黄金白银原油、汇率与美债收益率 · 支持时间轴回溯与日/时/分 K 线",
        icon: Globe,
      },
      {
        id: "research",
        label: "大盘与历史研究",
        desc: "纯看盘复盘 · 自由叠加常用技术指标（MA / BOLL / VOL / MACD / RSI / KDJ）",
        icon: LineChart,
      },
      {
        id: "intel",
        label: "资讯与 AI 投研",
        desc: "港美 A 三地市场温度计、长桥实时资讯、社区热议与 AI 多维研判",
        icon: Sparkles,
      },
    ],
  },
  {
    title: "量化实验室",
    items: [
      {
        id: "backtest",
        label: "单标的回测",
        desc: "1 标的 × 1 策略深度复盘：K 线买卖点、净值回撤与回合流水",
        icon: CandlestickChart,
      },
      {
        id: "portfolio",
        label: "多标的组合回测",
        desc: "共享资金池混买配比（如 50% 沪深300 + 50% 创业板/科创50）、分档仓位与周期再平衡",
        icon: Layers,
      },
      {
        id: "compare",
        label: "策略与标的横评",
        desc: "同股比多策略选最优策略 · 同策略比多股票选最优标的",
        icon: Trophy,
      },
      {
        id: "grid",
        label: "参数网格寻优",
        desc: "1D/2D 参数敏感性热力图与多目标排行榜",
        icon: Grid3X3,
      },
    ],
  },
  {
    title: "实盘与信号",
    items: [
      {
        id: "monitor",
        label: "实时监控看板",
        desc: "QuoteHub 监控启停、飞书机器人、三地观察池与信号风控流",
        icon: Radio,
      },
      {
        id: "paper",
        label: "实时模拟交易",
        desc: "监控策略模拟持仓、实时盯市浮盈亏、双写成交流水与长桥模拟盘对账（只读）",
        icon: Wallet,
      },
    ],
  },
  {
    title: "数据与系统",
    items: [
      {
        id: "cache",
        label: "缓存与配额",
        desc: "Parquet 原始缓存水位线、在线增量回补与月度免费配额账本",
        icon: Database,
      },
      {
        id: "ops",
        label: "运维中心",
        desc: "常驻守护、launchd 定时任务、1m 缺口巡检补洞与 cairn_ops.sqlite 错误热点",
        icon: Activity,
      },
      {
        id: "system",
        label: "连接与体检",
        desc: "Longbridge OAuth / Token 授权、Doctor 全链路体检与推送联调",
        icon: Stethoscope,
      },
    ],
  },
];

const ALL_NAV_ITEMS: NavItem[] = NAV_GROUPS.flatMap((g) => g.items);
const SIDEBAR_COLLAPSED_STORAGE_KEY = "cairn.ui.sidebar_collapsed.v1";

function sanitizeBool(raw: unknown): boolean | undefined {
  return typeof raw === "boolean" ? raw : undefined;
}

export default function App() {
  const route = useRoute();
  const activeTab = route.tab;
  const [mountedTabs, setMountedTabs] = useState<TabId[]>(() => [route.tab]);
  const [sidebarCollapsed, setSidebarCollapsed] = usePersistedState<boolean>(
    SIDEBAR_COLLAPSED_STORAGE_KEY,
    false,
    sanitizeBool
  );
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [copiedLink, setCopiedLink] = useState(false);

  useEffect(() => {
    setMountedTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]));
  }, [activeTab]);

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [cacheData, setCacheData] = useState<CacheResponse | null>(null);
  const [quotaData, setQuotaData] = useState<QuotaResponse | null>(null);
  const [strategiesData, setStrategiesData] = useState<StrategiesResponse | null>(null);
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authModalReason, setAuthModalReason] = useState<string | null>(null);
  const [resolvedNames, setResolvedNames] = useState<Record<string, string>>({});

  useEffect(() => {
    setMountedTabs((prev) => (prev.includes(activeTab) ? prev : [...prev, activeTab]));
    setMobileMenuOpen(false);
  }, [activeTab]);

  // Keep browser tab title informative with active route & primary symbol/asset context
  useEffect(() => {
    const params = new URLSearchParams(route.search);
    const stratParam = params.get("strategy")?.trim();
    const resolvedStrategyLabel = stratParam
      ? (strategiesData?.builtins ?? []).find((s) => s.type.toLowerCase() === stratParam.toLowerCase())?.display_name ?? stratParam
      : null;
    const ctx =
      params.get("symbol") ||
      params.get("asset") ||
      params.get("macro") ||
      resolvedStrategyLabel ||
      (params.get("view") === "macro_csi300" ? "沪深300 ETF" : null);
    setRouteDocumentTitle(route.tab, ctx);
  }, [route.tab, route.search, strategiesData]);

  const rememberSymbolName = useCallback((symbol: string, name: string) => {
    const sym = symbol.trim().toUpperCase();
    const cleanName = name.trim();
    if (!sym || !cleanName) return;
    setResolvedNames((prev) => (prev[sym] === cleanName ? prev : { ...prev, [sym]: cleanName }));
  }, []);

  const loadBootstrap = useCallback(async (notify = false) => {
    setRefreshing(true);
    try {
      const [ov, ca, qo, st, au] = await Promise.all([
        api.getOverview(),
        api.getCache(),
        api.getQuota(),
        api.getStrategies(),
        api.getAuthStatus(),
      ]);
      setOverview(ov);
      setCacheData(ca);
      setQuotaData(qo);
      setStrategiesData(st);
      setAuthStatus(au);
      if (notify) {
        toast.success("已刷新缓存与运行状态", { id: "cairn-bootstrap-refresh" });
      }
    } catch (err) {
      if (notify) {
        toast.error(err instanceof Error ? err.message : "刷新缓存与元数据失败");
      }
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadBootstrap();
  }, [loadBootstrap]);

  // Global interceptor: any AUTH_REQUIRED response immediately opens the browser OAuth/Token modal
  useEffect(() => {
    setAuthRequiredHandler((err) => {
      setAuthModalReason(err.message);
      setAuthModalOpen(true);
    });
    return () => setAuthRequiredHandler(null);
  }, []);

  const switchTab = useCallback((nextTab: TabId) => {
    navigateToTab(nextTab);
    setMobileMenuOpen(false);
  }, []);

  const handleOpenInWorkbench = useCallback((nextPreset: WorkbenchPreset) => {
    const query: QueryRecord = {
      symbol: nextPreset.symbol.trim().toUpperCase(),
      period: nextPreset.period || undefined,
      strategy: nextPreset.strategyType,
      focus: nextPreset.focusTime,
    };
    if (nextPreset.params) {
      for (const [k, v] of Object.entries(nextPreset.params)) {
        const num = typeof v === "boolean" ? (v ? 1 : 0) : Number(v);
        if (Number.isFinite(num)) {
          query[`p.${k}`] = num;
        }
      }
    }
    navigateDeepLink("backtest", query);
  }, []);

  const handleOpenInResearch = useCallback((nextPreset: { symbol: string; period?: Period }) => {
    navigateDeepLink("research", {
      symbol: nextPreset.symbol.trim().toUpperCase(),
      period: nextPreset.period && nextPreset.period !== "1h" ? nextPreset.period : undefined,
    });
  }, []);

  const handleCopyShareLink = useCallback(async () => {
    const href = window.location.href;
    try {
      await navigator.clipboard.writeText(href);
      setCopiedLink(true);
      toast.success("已复制当前页面链接", {
        id: "cairn-copy-link",
        description: `${window.location.pathname}${window.location.search}`,
      });
      window.setTimeout(() => setCopiedLink(false), 1800);
    } catch {
      toast.info("请手动复制浏览器地址栏链接", { description: href });
    }
  }, []);

  const handleAuthenticated = useCallback(
    (nextStatus: AuthStatus) => {
      setAuthStatus(nextStatus);
      setAuthModalOpen(false);
      setAuthModalReason(null);
      toast.success("Longbridge 已连接并热生效", {
        description: nextStatus.client_id_hint
          ? `${nextStatus.auth_mode.toUpperCase()} · ${nextStatus.client_id_hint}`
          : undefined,
      });
      void loadBootstrap();
    },
    [loadBootstrap]
  );

  const symbolNameMap = useMemo(() => {
    const map: Record<string, string> = { ...resolvedNames };
    if (cacheData?.symbol_names) {
      for (const [sym, name] of Object.entries(cacheData.symbol_names)) {
        if (name) map[sym.toUpperCase()] = name;
      }
    }
    for (const u of cacheData?.universe_symbols ?? []) {
      if (u.name && !map[u.symbol.toUpperCase()]) {
        map[u.symbol.toUpperCase()] = u.name;
      }
    }
    for (const item of cacheData?.items ?? []) {
      if (item.name && !map[item.symbol.toUpperCase()]) {
        map[item.symbol.toUpperCase()] = item.name;
      }
    }
    return map;
  }, [cacheData, resolvedNames]);

  const monitorLive = Boolean(
    overview?.runtime?.monitor_running || overview?.runtime?.external_monitor
  );

  const activeNavMeta = useMemo(
    () => ALL_NAV_ITEMS.find((i) => i.id === activeTab) ?? ALL_NAV_ITEMS[0],
    [activeTab]
  );

  const renderNavGroups = (collapsed: boolean) => (
    <div className="flex-1 overflow-y-auto px-2.5 py-3 space-y-4">
      {NAV_GROUPS.map((group) => (
        <div key={group.title} className="space-y-1">
          {!collapsed && (
            <div className="px-2.5 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
              {group.title}
            </div>
          )}
          {group.items.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            const href = getTabHref(item.id);
            return (
              <a
                key={item.id}
                href={href}
                aria-current={active ? "page" : undefined}
                title={collapsed ? `${item.label} — ${item.desc}` : undefined}
                onClick={(e) => {
                  if (isModifiedClick(e)) return;
                  e.preventDefault();
                  switchTab(item.id);
                }}
                className={`group relative w-full flex items-center ${
                  collapsed ? "justify-center px-2" : "justify-between px-2.5"
                } py-2 rounded-lg text-xs font-medium transition cursor-pointer ${
                  active
                    ? "bg-cyan-500/14 text-cyan-200 ring-1 ring-cyan-500/30 shadow-sm"
                    : "text-slate-400 hover:text-slate-100 hover:bg-slate-800/60"
                }`}
              >
                <span className="inline-flex items-center gap-2.5 min-w-0">
                  <Icon
                    className={`w-4 h-4 shrink-0 ${
                      active ? "text-cyan-300" : "text-slate-500 group-hover:text-slate-300"
                    }`}
                  />
                  {!collapsed && <span className="truncate">{item.label}</span>}
                </span>
                {item.id === "monitor" && monitorLive && (
                  <span
                    className={`h-2 w-2 rounded-full bg-emerald-400 shadow-sm shadow-emerald-400/60 ${
                      collapsed ? "absolute top-1.5 right-1.5" : "shrink-0"
                    }`}
                  />
                )}
              </a>
            );
          })}
        </div>
      ))}
    </div>
  );

  return (
    <div className="min-h-screen flex bg-[#060a13]">
      {/* Desktop Collapsible Left Enterprise Sidebar */}
      <aside
        className={`hidden lg:flex flex-col shrink-0 border-r border-slate-800/80 bg-[#080d18] sticky top-0 h-screen transition-[width] duration-200 z-30 ${
          sidebarCollapsed ? "w-[68px]" : "w-[228px]"
        }`}
      >
        {/* Brand Header */}
        <div className="h-14 px-3.5 border-b border-slate-800/80 flex items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-lg bg-gradient-to-br from-cyan-400/25 via-sky-500/20 to-emerald-400/25 border border-cyan-400/35 flex items-center justify-center shadow-inner shrink-0">
              <CairnMark />
            </div>
            {!sidebarCollapsed && (
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="text-sm font-bold tracking-tight text-slate-100">CAIRN</span>
                  <span className="text-[11px] font-medium text-slate-400">叠石量化</span>
                </div>
                <div className="text-[9px] text-slate-500 tracking-wider uppercase truncate">
                  HK · US · CN Terminal
                </div>
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={() => setSidebarCollapsed((v) => !v)}
            title={sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}
            className="p-1.5 rounded-md text-slate-500 hover:text-slate-200 hover:bg-slate-800/70 transition cursor-pointer shrink-0"
          >
            {sidebarCollapsed ? <ChevronRight className="w-3.5 h-3.5" /> : <ChevronLeft className="w-3.5 h-3.5" />}
          </button>
        </div>

        {/* Grouped Navigation */}
        {renderNavGroups(sidebarCollapsed)}

        {/* Sidebar Footer Safety Pill */}
        <div className="p-2.5 border-t border-slate-800/80 shrink-0">
          {sidebarCollapsed ? (
            <div
              title={`运行模式: ${overview?.execution_mode ?? "SIGNAL_ONLY"} (A 股硬锁定只读)`}
              className="flex justify-center py-1.5 rounded-lg bg-slate-900/80 border border-slate-800"
            >
              <Shield className="w-4 h-4 text-emerald-400" />
            </div>
          ) : (
            <div className="rounded-lg bg-slate-900/70 border border-slate-800/90 px-2.5 py-2 space-y-1">
              <div className="flex items-center justify-between text-[10px]">
                <span className="inline-flex items-center gap-1 font-semibold text-emerald-300 uppercase">
                  <Shield className="w-3 h-3" />
                  {overview?.execution_mode ?? "SIGNAL_ONLY"}
                </span>
                <span className="text-slate-500 font-mono-num">
                  {overview ? `${overview.cached_symbols_count} 缓存` : "--"}
                </span>
              </div>
              <div className="text-[10px] text-slate-500">
                Web 端只读护栏 · A 股硬锁定
              </div>
            </div>
          )}
        </div>
      </aside>

      {/* Mobile Drawer Sidebar */}
      {mobileMenuOpen && (
        <div className="lg:hidden fixed inset-0 z-50 flex">
          <div
            className="fixed inset-0 bg-black/65 backdrop-blur-xs"
            onClick={() => setMobileMenuOpen(false)}
          />
          <aside className="relative w-64 max-w-[82vw] bg-[#080d18] border-r border-slate-800 flex flex-col h-full z-10 shadow-2xl">
            <div className="h-14 px-4 border-b border-slate-800 flex items-center justify-between">
              <div className="flex items-center gap-2.5">
                <div className="h-8 w-8 rounded-lg bg-gradient-to-br from-cyan-400/25 via-sky-500/20 to-emerald-400/25 border border-cyan-400/35 flex items-center justify-center">
                  <CairnMark />
                </div>
                <span className="text-sm font-bold text-slate-100">CAIRN 叠石量化</span>
              </div>
              <button
                type="button"
                onClick={() => setMobileMenuOpen(false)}
                className="p-1.5 rounded-md text-slate-400 hover:text-slate-100"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            {renderNavGroups(false)}
          </aside>
        </div>
      )}

      {/* Right Workspace Column */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* Compact Top Global Status Bar */}
        <header className="sticky top-0 z-20 h-14 border-b border-slate-800/80 bg-[#070b14]/90 backdrop-blur-md px-4 sm:px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <button
              type="button"
              onClick={() => setMobileMenuOpen(true)}
              className="lg:hidden p-1.5 rounded-lg border border-slate-800 bg-slate-900/80 text-slate-300"
              aria-label="打开导航菜单"
            >
              <Menu className="w-4 h-4" />
            </button>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-semibold text-slate-100 truncate">
                  {activeNavMeta.label}
                </h1>
              </div>
              <p className="text-[11px] text-slate-500 truncate hidden md:block">
                {activeNavMeta.desc}
              </p>
            </div>
          </div>

          {/* Global Status Pills */}
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                setAuthModalReason(null);
                setAuthModalOpen(true);
              }}
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[11px] font-medium transition cursor-pointer ${
                authStatus?.ready
                  ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-300 hover:bg-emerald-500/20"
                  : "bg-amber-500/15 border-amber-500/40 text-amber-200 hover:bg-amber-500/25"
              }`}
              title="管理 Longbridge 连接与授权"
            >
              <Link2 className="w-3 h-3" />
              <span className="hidden sm:inline">
                {authStatus?.ready ? "Longbridge 已连接" : "点击授权 Longbridge"}
              </span>
            </button>

            {overview && (
              <div className="hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/90 border border-slate-800 text-[11px] font-mono-num text-slate-300">
                <span className="text-slate-500">配额</span>
                <span className="text-emerald-400 font-semibold">{overview.quota.used}</span>
                <span className="text-slate-600">/</span>
                <span>{overview.quota.budget}</span>
              </div>
            )}

            <button
              type="button"
              onClick={() => void handleCopyShareLink()}
              title="复制当前视图链接（含当前选项与参数）"
              className="inline-flex items-center gap-1 px-2 py-1.5 rounded-lg border border-slate-800 bg-slate-900/90 text-slate-400 hover:text-cyan-200 hover:border-cyan-500/40 transition cursor-pointer text-[11px]"
            >
              {copiedLink ? (
                <Check className="w-3.5 h-3.5 text-emerald-400" />
              ) : (
                <Share2 className="w-3.5 h-3.5" />
              )}
              <span className="hidden md:inline">{copiedLink ? "已复制" : "分享"}</span>
            </button>

            <button
              type="button"
              onClick={() => void loadBootstrap(true)}
              title="刷新缓存与元数据"
              className="p-1.5 rounded-lg border border-slate-800 bg-slate-900/90 text-slate-400 hover:text-slate-100 hover:border-slate-700 transition cursor-pointer"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin text-cyan-400" : ""}`} />
            </button>
          </div>
        </header>

        {/* Main Content Container (lazy-mounted & kept alive across tab switches; full-width fluid left-aligned) */}
        <main className="flex-1 w-full px-4 sm:px-6 py-5">
          {mountedTabs.includes("global") && (
            <div className={activeTab === "global" ? "" : "hidden"}>
              <GlobalMarketsView
                active={activeTab === "global"}
                onJumpResearch={handleOpenInResearch}
                onJumpBacktest={handleOpenInWorkbench}
              />
            </div>
          )}

          {mountedTabs.includes("research") && (
            <div className={activeTab === "research" ? "" : "hidden"}>
              <MarketResearchView
                active={activeTab === "research"}
                cacheItems={cacheData?.items ?? []}
                universeSymbols={cacheData?.universe_symbols ?? []}
                symbolNames={symbolNameMap}
                onJumpBacktest={handleOpenInWorkbench}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("intel") && (
            <div className={activeTab === "intel" ? "" : "hidden"}>
              <NewsAiView
                active={activeTab === "intel"}
                cacheItems={cacheData?.items ?? []}
                universeSymbols={cacheData?.universe_symbols ?? []}
                symbolNames={symbolNameMap}
                strategies={strategiesData?.builtins ?? []}
                aiStatus={strategiesData?.ai_status ?? null}
                onOpenInWorkbench={handleOpenInWorkbench}
                onResolveSymbolName={rememberSymbolName}
                onAiConfigSaved={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("backtest") && (
            <div className={activeTab === "backtest" ? "" : "hidden"}>
              <BacktestWorkbench
                active={activeTab === "backtest"}
                cacheItems={cacheData?.items ?? []}
                universeSymbols={cacheData?.universe_symbols ?? []}
                symbolNames={symbolNameMap}
                strategies={strategiesData?.builtins ?? []}
                aiStatus={strategiesData?.ai_status ?? null}
                onOpenCompare={() => switchTab("compare")}
                onOpenResearch={handleOpenInResearch}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("portfolio") && (
            <div className={activeTab === "portfolio" ? "" : "hidden"}>
              <PortfolioBacktestView
                active={activeTab === "portfolio"}
                strategies={strategiesData?.builtins ?? []}
                symbolNames={symbolNameMap}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("compare") && (
            <div className={activeTab === "compare" ? "" : "hidden"}>
              <StrategyCompareView
                active={activeTab === "compare"}
                cacheItems={cacheData?.items ?? []}
                universeSymbols={cacheData?.universe_symbols ?? []}
                symbolNames={symbolNameMap}
                strategies={strategiesData?.builtins ?? []}
                aiStatus={strategiesData?.ai_status ?? null}
                onOpenInWorkbench={handleOpenInWorkbench}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("grid") && (
            <div className={activeTab === "grid" ? "" : "hidden"}>
              <GridOptimizer
                active={activeTab === "grid"}
                cacheItems={cacheData?.items ?? []}
                universeSymbols={cacheData?.universe_symbols ?? []}
                symbolNames={symbolNameMap}
                strategies={strategiesData?.builtins ?? []}
                onLoadPreset={handleOpenInWorkbench}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("monitor") && (
            <div className={activeTab === "monitor" ? "" : "hidden"}>
              <LiveMonitorView
                active={activeTab === "monitor"}
                symbolNames={symbolNameMap}
                strategyBuiltins={strategiesData?.builtins ?? []}
                onInspectSignal={handleOpenInWorkbench}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("paper") && (
            <div className={activeTab === "paper" ? "" : "hidden"}>
              <PaperTradingView
                active={activeTab === "paper"}
                symbolNames={symbolNameMap}
                onInspectBacktest={handleOpenInWorkbench}
              />
            </div>
          )}

          {mountedTabs.includes("cache") && (
            <div className={activeTab === "cache" ? "" : "hidden"}>
              <CacheQuotaView
                active={activeTab === "cache"}
                authStatus={authStatus}
                cacheData={cacheData}
                quotaData={quotaData}
                symbolNames={symbolNameMap}
                onJumpBacktest={handleOpenInWorkbench}
                onJumpResearch={handleOpenInResearch}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("ops") && (
            <div className={activeTab === "ops" ? "" : "hidden"}>
              <OpsCenterView
                active={activeTab === "ops"}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}

          {mountedTabs.includes("system") && (
            <div className={activeTab === "system" ? "" : "hidden"}>
              <SystemConnectView
                authStatus={authStatus}
                symbolNames={symbolNameMap}
                aiStatus={strategiesData?.ai_status ?? null}
                onOpenAuthModal={() => {
                  setAuthModalReason(null);
                  setAuthModalOpen(true);
                }}
                onResolveSymbolName={rememberSymbolName}
                onDataChanged={() => void loadBootstrap()}
              />
            </div>
          )}
        </main>
      </div>

      {/* Global Browser OAuth / Token Connection Modal */}
      <AuthConnectModal
        open={authModalOpen}
        reasonMessage={authModalReason}
        initialStatus={authStatus}
        onClose={() => {
          setAuthModalOpen(false);
          setAuthModalReason(null);
        }}
        onAuthenticated={handleAuthenticated}
      />

      {/* Global Unified Toast Notification Viewport */}
      <ToastViewport />
    </div>
  );
}

function CairnMark() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <rect x="6" y="4" width="12" height="3.5" rx="1.75" fill="#38bdf8" />
      <rect x="4" y="10" width="16" height="4" rx="2" fill="#2dd4bf" />
      <rect x="2" y="16.5" width="20" height="4.5" rx="2.25" fill="#10b981" />
    </svg>
  );
}
