import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CandlestickChart,
  Database,
  Grid3X3,
  Link2,
  Radio,
  RefreshCw,
  Shield,
  Sparkles,
  Stethoscope,
} from "lucide-react";
import { AuthConnectModal } from "./components/AuthConnectModal";
import { ToastViewport, toast } from "./components/ui/Toast";
import { api, setAuthRequiredHandler } from "./lib/api";
import { BacktestWorkbench } from "./pages/BacktestWorkbench";
import { CacheQuotaView } from "./pages/CacheQuotaView";
import { GridOptimizer } from "./pages/GridOptimizer";
import { LiveMonitorView } from "./pages/LiveMonitorView";
import { NewsAiView } from "./pages/NewsAiView";
import { SystemConnectView } from "./pages/SystemConnectView";
import type {
  AuthStatus,
  CacheResponse,
  OverviewResponse,
  QuotaResponse,
  StrategiesResponse,
  TabId,
  WorkbenchPreset,
} from "./types/api";

const TABS: { id: TabId; label: string; icon: typeof CandlestickChart }[] = [
  { id: "backtest", label: "回测工作台", icon: CandlestickChart },
  { id: "grid", label: "参数网格寻优", icon: Grid3X3 },
  { id: "intel", label: "资讯与 AI", icon: Sparkles },
  { id: "cache", label: "缓存与配额", icon: Database },
  { id: "monitor", label: "实时监控看板", icon: Radio },
  { id: "system", label: "连接与体检", icon: Stethoscope },
];

export default function App() {
  const [activeTab, setActiveTab] = useState<TabId>("backtest");
  const [mountedTabs, setMountedTabs] = useState<TabId[]>(["backtest"]);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [cacheData, setCacheData] = useState<CacheResponse | null>(null);
  const [quotaData, setQuotaData] = useState<QuotaResponse | null>(null);
  const [strategiesData, setStrategiesData] = useState<StrategiesResponse | null>(null);
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [preset, setPreset] = useState<WorkbenchPreset | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authModalReason, setAuthModalReason] = useState<string | null>(null);
  const [resolvedNames, setResolvedNames] = useState<Record<string, string>>({});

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
    setMountedTabs((prev) => (prev.includes(nextTab) ? prev : [...prev, nextTab]));
    setActiveTab(nextTab);
  }, []);

  const handleOpenInWorkbench = useCallback(
    (nextPreset: WorkbenchPreset) => {
      setPreset({ ...nextPreset });
      switchTab("backtest");
    },
    [switchTab]
  );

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

  return (
    <div className="min-h-screen flex flex-col">
      {/* Top Institutional Navigation Bar */}
      <header className="sticky top-0 z-30 border-b border-slate-800/80 bg-[#070b14]/88 backdrop-blur-md">
        <div className="max-w-[1600px] mx-auto px-4 sm:px-6 h-15 flex items-center justify-between gap-4">
          {/* Brand */}
          <div className="flex items-center gap-3 shrink-0">
            <div className="h-8 w-8 rounded-lg bg-gradient-to-br from-cyan-400/25 via-sky-500/20 to-emerald-400/25 border border-cyan-400/35 flex items-center justify-center shadow-inner">
              <CairnMark />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="text-sm font-bold tracking-tight text-slate-100">CAIRN</span>
                <span className="text-[11px] font-medium text-slate-400 hidden sm:inline">叠石量化</span>
              </div>
              <div className="text-[10px] text-slate-500 tracking-wider uppercase hidden sm:block">
                HK · US · CN Quant Workbench
              </div>
            </div>
          </div>

          {/* Primary Navigation */}
          <nav className="flex items-center gap-1 rounded-xl bg-slate-900/80 p-1 border border-slate-800/90 overflow-x-auto">
            {TABS.map((t) => {
              const Icon = t.icon;
              const active = activeTab === t.id;
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => switchTab(t.id)}
                  className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap transition cursor-pointer ${
                    active
                      ? "bg-slate-800 text-cyan-300 shadow-sm ring-1 ring-cyan-500/25"
                      : "text-slate-400 hover:text-slate-100 hover:bg-slate-800/50"
                  }`}
                >
                  <Icon className="w-3.5 h-3.5" />
                  {t.label}
                  {t.id === "monitor" && monitorLive && (
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
                  )}
                </button>
              );
            })}
          </nav>

          {/* Right Status Pills */}
          <div className="hidden lg:flex items-center gap-2 shrink-0">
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
              {authStatus?.ready ? "Longbridge 已连接" : "点击授权 Longbridge"}
            </button>

            {overview && (
              <>
                <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/90 border border-slate-800 text-[11px] font-mono-num text-slate-300">
                  <span className="text-slate-500">配额</span>
                  <span className="text-emerald-400 font-semibold">{overview.quota.used}</span>
                  <span className="text-slate-600">/</span>
                  <span>{overview.quota.budget}</span>
                </div>
                <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/90 border border-slate-800 text-[11px] font-semibold text-slate-300 uppercase">
                  <Shield className="w-3 h-3 text-emerald-400" />
                  {overview.execution_mode}
                </div>
              </>
            )}
            <button
              type="button"
              onClick={() => void loadBootstrap(true)}
              title="刷新缓存与元数据"
              className="p-2 rounded-lg border border-slate-800 bg-slate-900/90 text-slate-400 hover:text-slate-100 hover:border-slate-700 transition cursor-pointer"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin text-cyan-400" : ""}`} />
            </button>
          </div>
        </div>
      </header>

      {/* Main Content Container (lazy-mounted & kept alive across tab switches so state/results are never lost) */}
      <main className="flex-1 max-w-[1600px] w-full mx-auto px-4 sm:px-6 py-5">
        {mountedTabs.includes("backtest") && (
          <div className={activeTab === "backtest" ? "" : "hidden"}>
            <BacktestWorkbench
              cacheItems={cacheData?.items ?? []}
              universeSymbols={cacheData?.universe_symbols ?? []}
              symbolNames={symbolNameMap}
              strategies={strategiesData?.builtins ?? []}
              aiStatus={strategiesData?.ai_status ?? null}
              preset={preset}
              onPresetConsumed={() => setPreset(null)}
              onResolveSymbolName={rememberSymbolName}
              onDataChanged={() => void loadBootstrap()}
            />
          </div>
        )}
        {mountedTabs.includes("grid") && (
          <div className={activeTab === "grid" ? "" : "hidden"}>
            <GridOptimizer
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
        {mountedTabs.includes("intel") && (
          <div className={activeTab === "intel" ? "" : "hidden"}>
            <NewsAiView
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
        {mountedTabs.includes("cache") && (
          <div className={activeTab === "cache" ? "" : "hidden"}>
            <CacheQuotaView
              cacheData={cacheData}
              quotaData={quotaData}
              symbolNames={symbolNameMap}
              onJumpBacktest={handleOpenInWorkbench}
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
              onInspectSignal={handleOpenInWorkbench}
              onResolveSymbolName={rememberSymbolName}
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
