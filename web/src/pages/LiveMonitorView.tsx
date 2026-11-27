import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Bell,
  Bot,
  Loader2,
  Lock,
  Pause,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Send,
  ShieldCheck,
  Square,
  Terminal,
  Trash2,
} from "lucide-react";
import { SymbolInput } from "../components/ui/SymbolInput";
import { api, formatIsoShort, marketBadgeStyle } from "../lib/api";
import type { MonitorSnapshot, Period, WorkbenchPreset } from "../types/api";

interface LiveMonitorViewProps {
  active?: boolean;
  symbolNames?: Record<string, string>;
  onInspectSignal: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

export function LiveMonitorView({
  active = true,
  symbolNames,
  onInspectSignal,
  onResolveSymbolName,
  onDataChanged,
}: LiveMonitorViewProps) {
  const [snapshot, setSnapshot] = useState<MonitorSnapshot | null>(null);
  const [streaming, setStreaming] = useState(true);
  const [connected, setConnected] = useState(false);
  const [logTab, setLogTab] = useState<"signals" | "orders" | "events">("signals");
  const [marketFilter, setMarketFilter] = useState<string>("ALL");
  const [sideFilter, setSideFilter] = useState<string>("ALL");
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<{ tone: "ok" | "err"; text: string } | null>(null);
  const [newWatchSymbol, setNewWatchSymbol] = useState<string>("");
  const [newWatchName, setNewWatchName] = useState<string>("");
  const [watchFilter, setWatchFilter] = useState<string>("");
  const [removingSymbol, setRemovingSymbol] = useState<string | null>(null);

  const fetchOnce = async () => {
    try {
      const snap = await api.getMonitorSnapshot();
      setSnapshot(snap);
    } catch {
      // ignore transient error
    }
  };

  const handleStartMonitor = async () => {
    setActionBusy("monitor");
    setActionMsg(null);
    try {
      await api.startMonitor(true);
      setActionMsg({ tone: "ok", text: "QuoteHub 实时监控已在安全信号模式 (SIGNAL_ONLY) 下启动。" });
      await fetchOnce();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setActionBusy(null);
    }
  };

  const handleStopMonitor = async () => {
    setActionBusy("monitor");
    setActionMsg(null);
    try {
      await api.stopMonitor();
      setActionMsg({ tone: "ok", text: "实时监控已停止并释放行情 WebSocket 连接。" });
      await fetchOnce();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setActionBusy(null);
    }
  };

  const handleToggleBot = async () => {
    const running = Boolean(snapshot?.runtime?.feishu_ws_running);
    setActionBusy("bot");
    setActionMsg(null);
    try {
      if (running) {
        await api.stopFeishuBot();
        setActionMsg({ tone: "ok", text: "飞书 WebSocket 机器人已停止。" });
      } else {
        await api.startFeishuBot();
        setActionMsg({ tone: "ok", text: "飞书 WebSocket 机器人已启动，可在飞书发送 /ping 测试。" });
      }
      await fetchOnce();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setActionBusy(null);
    }
  };

  const handleNotifyTest = async () => {
    setActionBusy("notify");
    setActionMsg(null);
    try {
      const res = await api.sendTestNotification("600519.SH");
      const summary = Object.entries(res.outcomes)
        .map(([k, ok]) => `${k}:${ok ? "✓" : "✗"}`)
        .join(" · ");
      setActionMsg({
        tone: res.feishu_error ? "err" : "ok",
        text: res.feishu_error ? `测试发送完成 (${summary})；飞书错误: ${res.feishu_error}` : `测试信号已送达 (${summary})`,
      });
      await fetchOnce();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setActionBusy(null);
    }
  };

  const handleAddWatchlist = async (explicitSymbol?: string, explicitName?: string) => {
    const sym = (explicitSymbol ?? newWatchSymbol).trim().toUpperCase();
    if (!sym) return;
    setActionBusy("watch_add");
    setActionMsg(null);
    try {
      const res = await api.addWatchlistSymbol({
        symbol: sym,
        name: (explicitName ?? newWatchName).trim(),
      });
      if (res.name) onResolveSymbolName?.(res.symbol, res.name);
      setNewWatchSymbol("");
      setNewWatchName("");
      setActionMsg({
        tone: "ok",
        text: res.added
          ? `已添加 ${res.symbol}${res.name ? ` ${res.name}` : ""} 至 ${res.market} 观察池（三端同步生效，共 ${res.total_count} 只）`
          : `${res.symbol}${res.name ? ` ${res.name}` : ""} 已在 ${res.market} 观察池中`,
      });
      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setActionBusy(null);
    }
  };

  const handleRemoveWatchlist = async (sym: string) => {
    setRemovingSymbol(sym);
    setActionMsg(null);
    try {
      const res = await api.removeWatchlistSymbol(sym);
      setActionMsg({
        tone: "ok",
        text: `已从 ${res.market} 观察池移除 ${res.symbol}${res.name ? ` ${res.name}` : ""}（剩余 ${res.total_count} 只）`,
      });
      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      setActionMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setRemovingSymbol(null);
    }
  };

  useEffect(() => {
    void fetchOnce();
  }, []);

  useEffect(() => {
    if (!streaming || !active) {
      setConnected(false);
      return;
    }
    const es = new EventSource("/api/monitor/stream?interval=3");
    es.onopen = () => setConnected(true);
    es.addEventListener("snapshot", (ev) => {
      try {
        const data = JSON.parse((ev as MessageEvent).data) as MonitorSnapshot;
        setSnapshot(data);
        setConnected(true);
      } catch {
        // ignore parse error
      }
    });
    es.onerror = () => {
      setConnected(false);
    };
    return () => {
      es.close();
      setConnected(false);
    };
  }, [streaming, active]);

  const filteredSignals = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.signals.filter((s) => {
      if (marketFilter !== "ALL" && s.market !== marketFilter) return false;
      if (sideFilter !== "ALL" && s.side !== sideFilter) return false;
      return true;
    });
  }, [snapshot, marketFilter, sideFilter]);

  const mergedSymbolNames = useMemo(() => {
    const map: Record<string, string> = { ...(symbolNames ?? {}) };
    for (const w of snapshot?.watchlist ?? []) {
      if (w.name) map[w.symbol.toUpperCase()] = w.name;
    }
    return map;
  }, [symbolNames, snapshot?.watchlist]);

  const groupedWatchlist = useMemo(() => {
    const groups: Record<string, MonitorSnapshot["watchlist"]> = { HK: [], US: [], CN: [] };
    for (const item of snapshot?.watchlist ?? []) {
      if (!groups[item.market]) groups[item.market] = [];
      groups[item.market].push(item);
    }
    return groups;
  }, [snapshot]);

  const modeBadge =
    snapshot?.execution_mode === "live"
      ? "bg-rose-500/15 text-rose-300 border-rose-500/40"
      : snapshot?.execution_mode === "paper"
      ? "bg-amber-500/15 text-amber-300 border-amber-500/40"
      : "bg-emerald-500/15 text-emerald-300 border-emerald-500/40";

  const runtime = snapshot?.runtime;
  const monitorRunning = Boolean(runtime?.monitor_running);
  const externalMon = runtime?.external_monitor ?? null;
  const feishuWsRunning = Boolean(runtime?.feishu_ws_running);

  return (
    <div className="space-y-5">
      {/* Live Status & Interactive Runtime Control Banner */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 px-4 py-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex flex-wrap items-center gap-3">
            <div className="inline-flex items-center gap-2 text-xs font-medium">
              <span className="relative flex h-2.5 w-2.5">
                {(monitorRunning || externalMon) && (
                  <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
                )}
                <span
                  className={`relative inline-flex rounded-full h-2.5 w-2.5 ${
                    monitorRunning || externalMon
                      ? "bg-emerald-400"
                      : connected
                      ? "bg-cyan-400"
                      : "bg-slate-500"
                  }`}
                />
              </span>
              <span className="text-slate-200">
                {monitorRunning
                  ? `QuoteHub 监控运行中 (${runtime?.subscribed_count ?? 0} 路 · ${runtime?.bars_received ?? 0} Bars)`
                  : externalMon
                  ? `外部监控进程运行中 (${externalMon.source} · PID ${externalMon.pid})`
                  : "QuoteHub 监控未启动"}
              </span>
            </div>

            <span className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-[11px] font-semibold uppercase ${modeBadge}`}>
              <ShieldCheck className="w-3.5 h-3.5" />
              模式: {snapshot?.execution_mode ?? "signal_only"}
            </span>

            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border border-amber-500/35 bg-amber-500/10 text-amber-300 text-[11px] font-medium">
              <Lock className="w-3 h-3" />
              A 股硬锁定只读
            </span>

            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-[11px] font-medium ${
                feishuWsRunning
                  ? "border-emerald-500/35 bg-emerald-500/15 text-emerald-300"
                  : snapshot?.feishu.app_configured
                  ? "border-cyan-500/30 bg-cyan-500/10 text-cyan-300"
                  : "border-slate-700 bg-slate-800/70 text-slate-400"
              }`}
            >
              <Bot className="w-3.5 h-3.5" />
              飞书机器人 {feishuWsRunning ? "· WS 运行中" : snapshot?.feishu.app_configured ? "· 已配置" : "· 未配置"}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {monitorRunning ? (
              <button
                type="button"
                disabled={actionBusy === "monitor"}
                onClick={() => void handleStopMonitor()}
                className="inline-flex items-center gap-1.5 rounded-lg bg-rose-500/20 border border-rose-500/40 px-3 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-500/30 disabled:opacity-50 transition cursor-pointer"
              >
                {actionBusy === "monitor" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Square className="w-3 h-3 fill-current" />}
                停止监控
              </button>
            ) : (
              <button
                type="button"
                disabled={actionBusy === "monitor" || Boolean(externalMon)}
                onClick={() => void handleStartMonitor()}
                title={externalMon ? "外部进程已占用唯一行情 WebSocket" : "以安全 SIGNAL_ONLY 模式启动 QuoteHub 单长连接实时监控"}
                className="inline-flex items-center gap-1.5 rounded-lg bg-gradient-to-r from-emerald-500 to-cyan-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-45 transition cursor-pointer"
              >
                {actionBusy === "monitor" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3 h-3 fill-current" />}
                启动实时监控
              </button>
            )}

            {snapshot?.feishu.app_configured && (
              <button
                type="button"
                disabled={actionBusy === "bot"}
                onClick={() => void handleToggleBot()}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800 disabled:opacity-50 transition cursor-pointer"
              >
                {actionBusy === "bot" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Bot className="w-3.5 h-3.5" />}
                {feishuWsRunning ? "停飞书 WS" : "启飞书 WS"}
              </button>
            )}

            <button
              type="button"
              disabled={actionBusy === "notify"}
              onClick={() => void handleNotifyTest()}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800 disabled:opacity-50 transition cursor-pointer"
            >
              {actionBusy === "notify" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3 h-3" />}
              测试通知
            </button>

            <button
              type="button"
              onClick={() => setStreaming((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 hover:bg-slate-800 transition cursor-pointer"
              title={connected ? "SSE 实时推送中" : "已暂停 SSE"}
            >
              {streaming ? <Pause className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
              {streaming ? "暂停刷新" : "恢复刷新"}
            </button>
            <button
              type="button"
              onClick={() => void fetchOnce()}
              className="p-1.5 rounded-lg border border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800 transition cursor-pointer"
              title="立即刷新"
            >
              <RefreshCw className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {externalMon && (
          <div className="flex items-center gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
            <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0" />
            <span>
              检测到外部监控进程（来源: {externalMon.source} · PID {externalMon.pid} · 模式 {externalMon.mode}）已占用账号唯一行情 WebSocket，本看板自动切换为只读实时观测模式。
            </span>
          </div>
        )}

        {actionMsg && (
          <div
            className={`rounded-lg border px-3 py-2 text-xs ${
              actionMsg.tone === "ok"
                ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                : "border-rose-500/35 bg-rose-500/10 text-rose-200"
            }`}
          >
            {actionMsg.text}
          </div>
        )}
      </div>

      {/* Watchlist Management Toolbar (Unified with CLI `cairn watchlist` & Feishu `/watch`) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 px-4 py-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5 flex-1 min-w-[280px]">
          <span className="text-xs font-semibold text-slate-200 shrink-0">管理三地观察池</span>
          <SymbolInput
            className="w-64"
            inputClassName="py-1.5"
            value={newWatchSymbol}
            symbolName={newWatchName || symbolNames?.[newWatchSymbol.trim().toUpperCase()]}
            onChange={(val) => {
              setNewWatchSymbol(val);
              setNewWatchName("");
            }}
            onSelectItem={(item) => {
              setNewWatchSymbol(item.symbol);
              setNewWatchName(item.name);
              if (item.name) onResolveSymbolName?.(item.symbol, item.name);
            }}
            onCatalogSynced={onDataChanged}
            placeholder="搜索代码或名称添加，如 工业富联 / NVDA / 腾讯"
          />
          <button
            type="button"
            disabled={actionBusy === "watch_add" || !newWatchSymbol.trim()}
            onClick={() => void handleAddWatchlist()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-45 transition cursor-pointer"
          >
            {actionBusy === "watch_add" ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Plus className="w-3.5 h-3.5" />
            )}
            添加到观察池
          </button>
          <span className="text-[11px] text-slate-500 hidden xl:inline">
            自动按代码后缀归类 HK / US / CN，与 CLI <code className="text-slate-400">cairn watchlist</code> 及飞书 <code className="text-slate-400">/watch</code> 共享
          </span>
        </div>

        <div className="relative w-56">
          <Search className="w-3.5 h-3.5 text-slate-500 pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2" />
          <input
            type="text"
            value={watchFilter}
            onChange={(e) => setWatchFilter(e.target.value)}
            placeholder="筛选观察池标的或名称..."
            className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 pl-8 pr-3 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:border-cyan-500 focus:outline-none"
          />
        </div>
      </div>

      {/* Three-Market Watchlist Matrix */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {(["HK", "US", "CN"] as const).map((mkt) => {
          const allItems = groupedWatchlist[mkt] ?? [];
          const q = watchFilter.trim().toLowerCase();
          const items = q
            ? allItems.filter(
                (w) =>
                  w.symbol.toLowerCase().includes(q) ||
                  (w.name || "").toLowerCase().includes(q)
              )
            : allItems;
          const mktTitle = mkt === "HK" ? "港股观察池 (HK)" : mkt === "US" ? "美股观察池 (US)" : "A 股观察池 (CN · 15m 延迟)";
          return (
            <div key={mkt} className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-3">
              <div className="flex items-center justify-between border-b border-slate-800/70 pb-2.5">
                <div className="flex items-center gap-2">
                  <span className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold ${marketBadgeStyle(mkt)}`}>
                    {mkt}
                  </span>
                  <h3 className="text-xs font-semibold text-slate-100">{mktTitle}</h3>
                </div>
                <span className="text-[11px] text-slate-500 font-mono-num">
                  {q ? `${items.length} / ${allItems.length} 只` : `${allItems.length} 只`}
                </span>
              </div>

              <div className="space-y-2 max-h-[460px] overflow-y-auto pr-1">
                {items.length === 0 ? (
                  <p className="text-xs text-slate-500 py-3 text-center">
                    {q ? "无匹配标的" : "未在 universe.yaml 中配置标的"}
                  </p>
                ) : (
                  items.map((w) => {
                    const isDeleting = removingSymbol === w.symbol;
                    return (
                      <div
                        key={w.symbol}
                        className="group rounded-lg border border-slate-800/80 bg-slate-900/55 px-3 py-2.5 flex items-center justify-between gap-2 hover:border-slate-700 transition"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <span className="font-mono-num text-xs font-semibold text-slate-100">{w.symbol}</span>
                            {w.name && <span className="text-[11px] text-slate-400 truncate">{w.name}</span>}
                            {w.cn_hard_locked && (
                              <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-500/10 text-amber-300 border border-amber-500/25 shrink-0">
                                只读
                              </span>
                            )}
                          </div>
                          <div className="text-[11px] text-slate-500 font-mono-num mt-0.5">
                            {w.cached_period
                              ? `${w.cached_period} · ${w.bar_count.toLocaleString()} bars · ${formatIsoShort(w.latest_bar_ts)}`
                              : "尚未同步本地缓存"}
                          </div>
                        </div>
                        <div className="flex items-center gap-2 shrink-0">
                          <div className="text-right">
                            <div className="font-mono-num text-sm font-semibold text-slate-100">
                              {w.latest_close !== null ? w.latest_close.toFixed(3) : "—"}
                            </div>
                            {w.cached_period && (
                              <button
                                type="button"
                                onClick={() =>
                                  onInspectSignal({
                                    symbol: w.symbol,
                                    period: w.cached_period as Period,
                                  })
                                }
                                className="text-[11px] text-cyan-400 hover:text-cyan-300 inline-flex items-center gap-0.5 cursor-pointer"
                              >
                                看图 <ArrowUpRight className="w-3 h-3" />
                              </button>
                            )}
                          </div>
                          <button
                            type="button"
                            disabled={isDeleting}
                            onClick={() => void handleRemoveWatchlist(w.symbol)}
                            title={`从观察池移除 ${w.symbol}`}
                            aria-label={`移除 ${w.symbol}`}
                            className="p-1.5 rounded-md text-slate-500 hover:text-rose-300 hover:bg-rose-500/15 opacity-70 group-hover:opacity-100 disabled:opacity-40 transition cursor-pointer"
                          >
                            {isDeleting ? (
                              <Loader2 className="w-3.5 h-3.5 animate-spin text-rose-400" />
                            ) : (
                              <Trash2 className="w-3.5 h-3.5" />
                            )}
                          </button>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* Configured Strategies Strip */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Radio className="w-4 h-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">已配置监控策略 (`config/strategies.yaml`)</h3>
          </div>
          <span className="text-[11px] text-slate-500">
            点击上方「启动实时监控」即可直接开启单长连接监听并实时落盘
          </span>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          {(snapshot?.strategies ?? []).map((st) => (
            <div
              key={st.name}
              className={`rounded-lg border p-3 space-y-2 ${
                st.enabled
                  ? "border-slate-700/80 bg-slate-900/60"
                  : "border-slate-800/60 bg-slate-950/40 opacity-65"
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <div>
                  <div className="text-xs font-semibold text-slate-100 font-mono-num">{st.name}</div>
                  <div className="text-[11px] text-slate-500">
                    {st.type} · {st.period} · {st.symbols.length} 只标的
                  </div>
                </div>
                <span
                  className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                    st.enabled
                      ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                      : "bg-slate-800 text-slate-400 border-slate-700"
                  }`}
                >
                  {st.enabled ? "已启用" : "已停用"}
                </span>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(st.params).map(([k, v]) => (
                  <span
                    key={k}
                    className="px-1.5 py-0.5 rounded bg-slate-950/80 border border-slate-800 text-[10px] font-mono-num text-slate-300"
                  >
                    {k}:{v}
                  </span>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Signals & Orders Audit Feed */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setLogTab("signals")}
              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                logTab === "signals" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Bell className="w-3.5 h-3.5" />
              实盘信号审计流 ({snapshot?.summary.total_signals ?? 0})
            </button>
            <button
              type="button"
              onClick={() => setLogTab("orders")}
              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                logTab === "orders" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Activity className="w-3.5 h-3.5" />
              风控 / 订单审计 ({snapshot?.summary.total_orders ?? 0})
            </button>
            <button
              type="button"
              onClick={() => setLogTab("events")}
              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                logTab === "events" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Terminal className="w-3.5 h-3.5" />
              实时运行日志 ({runtime?.recent_events.length ?? 0})
            </button>
          </div>

          {logTab === "signals" && (
            <div className="flex items-center gap-2">
              <div className="flex items-center gap-1 text-[11px]">
                {(["ALL", "HK", "US", "CN"] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setMarketFilter(m)}
                    className={`px-2 py-1 rounded transition ${
                      marketFilter === m ? "bg-cyan-500/20 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
              <div className="flex items-center gap-1 text-[11px] border-l border-slate-800 pl-2">
                {(["ALL", "BUY", "SELL"] as const).map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => setSideFilter(s)}
                    className={`px-2 py-1 rounded transition ${
                      sideFilter === s ? "bg-cyan-500/20 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {s}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        <div className="overflow-x-auto max-h-[400px]">
          {logTab === "signals" ? (
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">K 线时间</th>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">策略</th>
                  <th className="px-4 py-2.5">方向</th>
                  <th className="px-4 py-2.5 text-right">触发价</th>
                  <th className="px-4 py-2.5">指标快照 & 原因</th>
                  <th className="px-4 py-2.5 text-right">复盘</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {filteredSignals.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="px-4 py-10 text-center text-slate-500 font-sans">
                      暂无信号记录 — 可点击上方「测试通知」验证通道，或点击「启动实时监控」接收实时收盘定型信号
                    </td>
                  </tr>
                ) : (
                  filteredSignals.map((sig) => (
                    <tr key={sig.signal_id} className="hover:bg-slate-800/45 transition">
                      <td className="px-4 py-2.5 text-slate-300 whitespace-nowrap">{formatIsoShort(sig.bar_ts)}</td>
                      <td className="px-4 py-2.5">
                        <div className="flex items-center gap-1.5">
                          <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(sig.market)}`}>
                            {sig.market}
                          </span>
                          <div>
                            <div className="font-semibold text-slate-100">{sig.symbol}</div>
                            {mergedSymbolNames[sig.symbol.toUpperCase()] && (
                              <div className="text-[11px] text-slate-500 font-sans">
                                {mergedSymbolNames[sig.symbol.toUpperCase()]}
                              </div>
                            )}
                          </div>
                        </div>
                      </td>
                      <td className="px-4 py-2.5 text-slate-300">{sig.strategy}</td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`px-2 py-0.5 rounded text-[10px] font-semibold border ${
                            sig.side === "BUY"
                              ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                              : "bg-rose-500/15 text-rose-300 border-rose-500/35"
                          }`}
                        >
                          {sig.side}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-right text-slate-100">{sig.price.toFixed(3)}</td>
                      <td className="px-4 py-2.5 font-sans">
                        <div className="text-slate-200">{sig.reason}</div>
                        {Object.keys(sig.indicators).length > 0 && (
                          <div className="flex flex-wrap gap-1 mt-1 font-mono-num">
                            {Object.entries(sig.indicators).map(([k, v]) => (
                              <span key={k} className="px-1.5 py-0.5 rounded bg-slate-900 text-[10px] text-slate-400">
                                {k}={String(v)}
                              </span>
                            ))}
                          </div>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-right font-sans">
                        <button
                          type="button"
                          onClick={() =>
                            onInspectSignal({
                              symbol: sig.symbol,
                              period: sig.period,
                              focusTime: Math.floor(new Date(sig.bar_ts).getTime() / 1000),
                            })
                          }
                          className="text-cyan-400 hover:text-cyan-300 font-medium cursor-pointer"
                        >
                          K 线复盘 →
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          ) : logTab === "orders" ? (
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">时间</th>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">模式</th>
                  <th className="px-4 py-2.5">方向 / 类型</th>
                  <th className="px-4 py-2.5 text-right">股数 / 价格</th>
                  <th className="px-4 py-2.5">状态</th>
                  <th className="px-4 py-2.5">风控 / 回执说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {(snapshot?.orders ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={7} className="px-4 py-10 text-center text-slate-500 font-sans">
                      暂无订单或风控拦截记录（当前处于安全信号模式）
                    </td>
                  </tr>
                ) : (
                  snapshot!.orders.map((ord) => (
                    <tr key={ord.client_request_id} className="hover:bg-slate-800/45">
                      <td className="px-4 py-2.5 text-slate-300">{formatIsoShort(ord.created_at)}</td>
                      <td className="px-4 py-2.5">
                        <div className="font-semibold text-slate-100">{ord.symbol}</div>
                        {mergedSymbolNames[ord.symbol.toUpperCase()] && (
                          <div className="text-[11px] text-slate-500 font-sans">
                            {mergedSymbolNames[ord.symbol.toUpperCase()]}
                          </div>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-slate-400">{ord.mode}</td>
                      <td className="px-4 py-2.5 text-slate-200">
                        {ord.side} · {ord.order_type}
                      </td>
                      <td className="px-4 py-2.5 text-right text-slate-200">
                        {ord.quantity.toLocaleString()} @ {ord.price !== null ? ord.price.toFixed(3) : "MKT"}
                      </td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`px-2 py-0.5 rounded text-[10px] font-semibold ${
                            ord.status.includes("REJECT") || ord.status.includes("BLOCK")
                              ? "bg-rose-500/15 text-rose-300"
                              : "bg-cyan-500/15 text-cyan-300"
                          }`}
                        >
                          {ord.status}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-slate-300 font-sans">{ord.message || "—"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          ) : (
            <div className="divide-y divide-slate-800/60 font-mono-num text-xs">
              {(runtime?.recent_events ?? []).length === 0 ? (
                <div className="px-4 py-10 text-center text-slate-500 font-sans">
                  暂无实时事件 — 启动实时监控或发送测试通知后，确认 K 线与系统日志将实时滚屏呈现
                </div>
              ) : (
                runtime!.recent_events.map((ev, i) => (
                  <div key={`${ev.timestamp}-${i}`} className="px-4 py-2 flex items-start gap-3 hover:bg-slate-800/35">
                    <span className="text-slate-500 shrink-0 text-[11px]">{formatIsoShort(ev.timestamp)}</span>
                    <span
                      className={`px-1.5 py-0.5 rounded text-[10px] uppercase shrink-0 ${
                        ev.kind === "signal"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : ev.kind === "warning"
                          ? "bg-amber-500/15 text-amber-300"
                          : ev.kind === "error"
                          ? "bg-rose-500/15 text-rose-300"
                          : ev.kind === "bar"
                          ? "bg-cyan-500/15 text-cyan-300"
                          : "bg-slate-800 text-slate-300"
                      }`}
                    >
                      {ev.kind}
                    </span>
                    <span className="text-slate-200 font-sans">{ev.message}</span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
