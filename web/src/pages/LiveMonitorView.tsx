import { Fragment, useEffect, useId, useMemo, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Bell,
  Bookmark,
  Bot,
  Check,
  CheckSquare,
  ChevronDown,
  ChevronRight,
  Clock,
  Edit3,
  Loader2,
  Lock,
  Pause,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Save,
  Search,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { Alert } from "../components/ui/Alert";
import { Select, type SelectOption } from "../components/ui/Select";
import {
  StrategyParamsModal,
  buildStrategyParamDefaults,
  countCustomizedParams,
} from "../components/ui/StrategyParamsFields";
import { StrategySelect } from "../components/ui/StrategySelect";
import { SymbolMultiInput } from "../components/ui/SymbolInput";
import { toast } from "../components/ui/Toast";
import { api, formatIsoShort, marketBadgeStyle } from "../lib/api";
import { toUnixSeconds } from "../lib/date";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  ConfiguredStrategy,
  MonitorSnapshot,
  MonitorSyncStatus,
  Period,
  SignalLogRecord,
  StrategyMeta,
  WorkbenchPreset,
} from "../types/api";

interface LiveMonitorViewProps {
  active?: boolean;
  symbolNames?: Record<string, string>;
  strategyBuiltins?: StrategyMeta[];
  onInspectSignal: (preset: WorkbenchPreset) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

const CHANNEL_LABELS: Record<string, string> = {
  feishu: "飞书",
  weixin: "微信",
  macos: "macOS",
};

const STRATEGY_PERIOD_OPTIONS: SelectOption<Period>[] = [
  { value: "day", label: "day", hint: "D1 盘后" },
  { value: "1m", label: "1m", hint: "盘中分钟" },
  { value: "5m", label: "5m", hint: "盘中分钟" },
  { value: "15m", label: "15m", hint: "盘中分钟" },
  { value: "1h", label: "1h", hint: "盘中小时" },
];

function normalizeStrategyParams(
  raw?: Record<string, unknown> | null
): Record<string, number> | undefined {
  if (!raw) return undefined;
  const out: Record<string, number> = {};
  let hasAny = false;
  for (const [k, v] of Object.entries(raw)) {
    const num = typeof v === "boolean" ? (v ? 1 : 0) : Number(v);
    if (Number.isFinite(num)) {
      out[k] = num;
      hasAny = true;
    }
  }
  return hasAny ? out : undefined;
}

export function LiveMonitorView({
  active = true,
  symbolNames,
  strategyBuiltins = [],
  onInspectSignal,
  onResolveSymbolName,
  onDataChanged,
}: LiveMonitorViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("monitor"), []);

  const [snapshot, setSnapshot] = useState<MonitorSnapshot | null>(null);
  const [streaming, setStreaming] = useState(true);
  const [connected, setConnected] = useState(false);
  const [logTab, setLogTab] = useState<"signals" | "orders" | "events">(() =>
    readEnumParam(initialQuery, "tab", ["signals", "orders", "events"] as const, "signals")
  );
  const [marketFilter, setMarketFilter] = useState<string>(() =>
    readEnumParam(initialQuery, "market", ["ALL", "HK", "US", "CN"] as const, "ALL")
  );
  const [sideFilter, setSideFilter] = useState<string>(() =>
    readEnumParam(initialQuery, "side", ["ALL", "BUY", "SELL"] as const, "ALL")
  );

  useTabQuerySync(
    "monitor",
    active,
    {
      tab: logTab !== "signals" ? logTab : undefined,
      market: marketFilter !== "ALL" ? marketFilter : undefined,
      side: sideFilter !== "ALL" ? sideFilter : undefined,
    },
    (params) => {
      setLogTab(readEnumParam(params, "tab", ["signals", "orders", "events"] as const, "signals"));
      setMarketFilter(readEnumParam(params, "market", ["ALL", "HK", "US", "CN"] as const, "ALL"));
      setSideFilter(readEnumParam(params, "side", ["ALL", "BUY", "SELL"] as const, "ALL"));
    }
  );
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [newWatchSymbols, setNewWatchSymbols] = useState<string[]>([]);
  const [pendingWatchNames, setPendingWatchNames] = useState<Record<string, string>>({});
  const [watchFilter, setWatchFilter] = useState<string>("");
  const [removingSymbol, setRemovingSymbol] = useState<string | null>(null);
  const [manageMode, setManageMode] = useState<boolean>(false);
  const [selectedSymbols, setSelectedSymbols] = useState<string[]>([]);
  const [confirmBatchDelete, setConfirmBatchDelete] = useState<boolean>(false);

  // Dynamic Monitor Strategy CRUD (SQLite) & Channel Toggle state
  const [editingStrategy, setEditingStrategy] = useState<{
    isNew: boolean;
    name: string;
    type: string;
    period: Period;
    symbols: string[];
    channels: string[];
    feishuTargets: string[];
    buyOnly: boolean;
    enabled: boolean;
    params: Record<string, number>;
  } | null>(null);
  const [paramsModalOpen, setParamsModalOpen] = useState(false);
  const [strategySaving, setStrategySaving] = useState(false);
  const [channelBusyKey, setChannelBusyKey] = useState<string | null>(null);
  const [macroBusy, setMacroBusy] = useState(false);
  const [macroSchedBusy, setMacroSchedBusy] = useState(false);

  // Compact strategy table filters & row expansion state
  const strategyTableHeadingId = useId();
  const [strategySearch, setStrategySearch] = useState<string>("");
  const [strategyPeriodFilter, setStrategyPeriodFilter] = useState<"ALL" | "D1" | "INTRADAY">("ALL");
  const [strategyStatusFilter, setStrategyStatusFilter] = useState<"ALL" | "ENABLED" | "DISABLED">("ALL");
  const [expandedStrategies, setExpandedStrategies] = useState<Record<string, boolean>>({});

  const toggleStrategyExpanded = (name: string) => {
    setExpandedStrategies((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  const strategyMetaByType = useMemo(() => {
    const map: Record<string, StrategyMeta> = {};
    for (const b of strategyBuiltins) {
      map[b.type] = b;
    }
    return map;
  }, [strategyBuiltins]);

  const editingStrategyMeta = useMemo<StrategyMeta | null>(() => {
    if (!editingStrategy) return null;
    return strategyBuiltins.find((b) => b.type === editingStrategy.type) ?? null;
  }, [editingStrategy, strategyBuiltins]);

  const strategyTypeChoices = useMemo<
    Pick<StrategyMeta, "type" | "display_name" | "category" | "description">[]
  >(
    () =>
      strategyBuiltins.length > 0
        ? strategyBuiltins
        : [
            { type: "macro_all_weather", display_name: "五维宏观全天候打分卡", category: "macro", description: "" },
            { type: "ema_cross", display_name: "EMA 双均线交叉", category: "classic", description: "" },
            { type: "rsi_reversion", display_name: "RSI + 布林带均值回归", category: "classic", description: "" },
            { type: "orb_breakout", display_name: "ORB 开盘区间突破", category: "classic", description: "" },
          ],
    [strategyBuiltins]
  );

  const openNewStrategyEditor = () => {
    const defaultType = strategyBuiltins[0]?.type ?? "macro_all_weather";
    const meta = strategyBuiltins.find((b) => b.type === defaultType);
    const defaultParams = buildStrategyParamDefaults(meta?.params ?? []);
    setEditingStrategy({
      isNew: true,
      name: `${defaultType}_custom`,
      type: defaultType,
      period: defaultType.includes("macro") || defaultType === "etf_flow_regime" ? "day" : "1m",
      symbols: ["159915.SZ"],
      channels: [],
      feishuTargets: [],
      buyOnly: false,
      enabled: true,
      params: defaultParams,
    });
  };

  const openEditStrategyEditor = (st: ConfiguredStrategy) => {
    const meta = strategyBuiltins.find((b) => b.type === st.type);
    const mergedParams = {
      ...buildStrategyParamDefaults(meta?.params ?? []),
      ...(st.params ?? {}),
    };
    const subscribedFeishuTargets = (snapshot?.feishu_targets ?? [])
      .filter((t) => !t.receive_all && t.strategies.includes(st.name))
      .map((t) => t.receive_id);
    setEditingStrategy({
      isNew: false,
      name: st.name,
      type: st.type,
      period: st.period,
      symbols: [...st.symbols],
      channels: st.channels ?? [],
      feishuTargets: subscribedFeishuTargets,
      buyOnly: Boolean(st.buy_only),
      enabled: st.enabled,
      params: mergedParams,
    });
  };

  const notifyStrategySync = (baseMsg: string, sync?: MonitorSyncStatus, variant: "success" | "info" = "success") => {
    if (sync?.action === "reload_failed") {
      toast.warning(`${baseMsg}，但实时监控热重载失败（已安全停止旧监控）`, {
        description: sync.error,
      });
      return;
    }
    const desc =
      sync?.action === "stopped"
        ? "已无启用的盘中策略，QuoteHub 实时监控已自动停止"
        : sync?.action === "reloaded"
        ? "运行中的 QuoteHub 实时监控已自动热重载"
        : undefined;
    if (variant === "info") {
      toast.info(baseMsg, desc ? { description: desc } : undefined);
    } else {
      toast.success(baseMsg, desc ? { description: desc } : undefined);
    }
  };

  const handleSaveStrategy = async () => {
    if (!editingStrategy) return;
    const syms = Array.from(
      new Set(editingStrategy.symbols.map((s) => s.trim().toUpperCase()).filter(Boolean))
    );
    if (!editingStrategy.name.trim()) {
      toast.warning("请输入策略实例名称");
      return;
    }
    if (syms.length === 0) {
      toast.warning("请至少选择一个监听标的（如 159915.SZ）");
      return;
    }
    setStrategySaving(true);
    try {
      const res = await api.upsertMonitorStrategy({
        name: editingStrategy.name.trim(),
        type: editingStrategy.type,
        enabled: editingStrategy.enabled,
        period: editingStrategy.period,
        symbols: syms,
        params: editingStrategy.params,
        channels: editingStrategy.channels,
        buy_only: editingStrategy.buyOnly,
        feishu_targets: editingStrategy.feishuTargets,
      });
      notifyStrategySync(
        editingStrategy.isNew ? "已新增监控策略（已存入数据库）" : "监控策略已更新",
        res.monitor_sync
      );
      setParamsModalOpen(false);
      setEditingStrategy(null);
      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存策略失败");
    } finally {
      setStrategySaving(false);
    }
  };

  const handleToggleStrategyEnabled = async (st: ConfiguredStrategy) => {
    setStrategySaving(true);
    try {
      const res = await api.upsertMonitorStrategy({
        name: st.name,
        type: st.type,
        enabled: !st.enabled,
        period: st.period,
        symbols: st.symbols,
        params: st.params ?? {},
        channels: st.channels ?? [],
        buy_only: Boolean(st.buy_only),
      });
      notifyStrategySync(`策略 ${st.name} 已${!st.enabled ? "启用" : "停用"}`, res.monitor_sync);
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换策略状态失败");
    } finally {
      setStrategySaving(false);
    }
  };

  const handleDeleteStrategy = async (name: string) => {
    setStrategySaving(true);
    try {
      const res = await api.deleteMonitorStrategy(name);
      notifyStrategySync(`已删除监控策略 ${name}`, res.monitor_sync, "info");
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除策略失败");
    } finally {
      setStrategySaving(false);
    }
  };

  const handleToggleChannel = async (key: string, enabled: boolean) => {
    setChannelBusyKey(key);
    try {
      await api.toggleChannel(key, enabled);
      await fetchOnce();
      toast.success(`已${enabled ? "启用" : "停用"}通知渠道：${CHANNEL_LABELS[key] ?? key}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换推送渠道失败");
    } finally {
      setChannelBusyKey(null);
    }
  };

  const handleRunMacroScan = async (forceNotify: boolean) => {
    setMacroBusy(true);
    try {
      const res = await api.runMacroSignalScan({
        sync_data: true,
        refresh_macro: true,
        notify: true,
        force_notify: forceNotify,
      });
      await fetchOnce();
      const first = res.results[0];
      const failedChannels = Array.from(
        new Set(
          res.results.flatMap((r) =>
            Object.entries(r.notify_outcomes ?? {})
              .filter(([, ok]) => !ok)
              .map(([k]) => k)
          )
        )
      );
      if (failedChannels.length > 0) {
        const hasWxFail = failedChannels.includes("weixin");
        toast.warning(
          `部分通道推送失败（失败: ${failedChannels.join(", ")}）`,
          {
            description: hasWxFail
              ? "微信 iLink 超过 24 小时未互动会话已过期（ret=-2），请在微信给机器人发任意消息（如 /ping）激活后再试"
              : first?.ok
              ? `${first.symbol} (${first.latest_date}) 目标仓位 ${first.target_weight_pct ?? 0}%`
              : undefined,
            duration: 7000,
          }
        );
      } else {
        toast.success(
          forceNotify
            ? `已按已勾选渠道发送状态快照（非交易信号，共 ${res.sent_count} 条）`
            : res.sent_count > 0
            ? `检测到新信号并已推送（${res.sent_count} 条）`
            : "盘后巡检完成：今日目标仓位无变动",
          {
            description: first?.ok
              ? `${first.symbol} (${first.latest_date}) 目标仓位 ${first.target_weight_pct ?? 0}%`
              : undefined,
          }
        );
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "盘后巡检失败");
    } finally {
      setMacroBusy(false);
    }
  };

  const handleToggleMacroSchedule = async (enabled: boolean) => {
    setMacroSchedBusy(true);
    try {
      const schedHour = snapshot?.macro_signal?.schedule?.hour ?? 16;
      const schedMin = snapshot?.macro_signal?.schedule?.minute ?? 55;
      const schedLabel = `${String(schedHour).padStart(2, "0")}:${String(schedMin).padStart(2, "0")}`;
      await api.updateMacroSignalSchedule({ enabled, hour: schedHour, minute: schedMin });
      await fetchOnce();
      toast.success(enabled ? `已开启工作日 ${schedLabel} 盘后自动巡检` : "已关闭盘后自动巡检定时任务");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "更新定时任务失败");
    } finally {
      setMacroSchedBusy(false);
    }
  };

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
    try {
      await api.startMonitor(true);
      toast.success("QuoteHub 实时监控已启动", {
        description: "安全信号模式 (SIGNAL_ONLY) · A 股硬锁定只读",
      });
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const handleStopMonitor = async () => {
    setActionBusy("monitor");
    try {
      await api.stopMonitor();
      toast.info("实时监控已停止", {
        description: "已释放唯一行情 WebSocket 连接",
      });
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const handleToggleBot = async () => {
    const running = Boolean(snapshot?.runtime?.feishu_ws_running);
    setActionBusy("bot");
    try {
      if (running) {
        await api.stopFeishuBot();
        toast.info("飞书 WebSocket 机器人已停止");
      } else {
        await api.startFeishuBot();
        toast.success("飞书 WebSocket 机器人已启动", {
          description: "可在飞书发送 /ping 测试连通性",
        });
      }
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const handleNotifyTest = async () => {
    setActionBusy("notify");
    try {
      const res = await api.sendTestNotification("600519.SH");
      const summary = Object.entries(res.outcomes)
        .map(([k, ok]) => `${k}:${ok ? "✓" : "✗"}`)
        .join(" · ");
      if (res.feishu_error) {
        toast.warning(`测试发送完成 (${summary})`, {
          description: `飞书错误: ${res.feishu_error}`,
        });
      } else {
        toast.success(`测试信号已送达 (${summary})`);
      }
      await fetchOnce();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const handleBatchAddWatchlist = async () => {
    const cleanSyms = Array.from(
      new Set(newWatchSymbols.map((s) => s.trim().toUpperCase()).filter(Boolean))
    );
    if (cleanSyms.length === 0) return;
    setActionBusy("watch_add");
    try {
      const items = cleanSyms.map((sym) => ({
        symbol: sym,
        name: (pendingWatchNames[sym] || symbolNames?.[sym] || "").trim(),
      }));
      const res = await api.batchAddWatchlist({ items });
      for (const entry of [...res.added, ...res.already_exists]) {
        if (entry.name) onResolveSymbolName?.(entry.symbol, entry.name);
      }
      setNewWatchSymbols([]);
      setPendingWatchNames({});

      if (res.added_count > 0) {
        if (res.added_count === 1 && res.already_exists_count === 0 && res.invalid_count === 0) {
          const one = res.added[0];
          const label = `${one.symbol}${one.name ? ` ${one.name}` : ""}`;
          toast.success(`已添加 ${label} 至 ${one.market} 观察池`, {
            description: `三端同步生效，当前共 ${res.total_count} 只标的`,
          });
        } else {
          const extras: string[] = [];
          if (res.already_exists_count > 0) extras.push(`跳过 ${res.already_exists_count} 只已存在`);
          if (res.invalid_count > 0) extras.push(`${res.invalid_count} 只无效`);
          const preview = res.added
            .slice(0, 4)
            .map((x) => x.symbol)
            .join(" · ");
          toast.success(
            `已批量添加 ${res.added_count} 只标的${extras.length ? `（${extras.join("，")}）` : ""}`,
            {
              description: `${preview}${res.added.length > 4 ? " 等" : ""} · 当前共 ${res.total_count} 只`,
            }
          );
        }
      } else if (res.already_exists_count > 0) {
        if (res.already_exists_count === 1 && res.invalid_count === 0) {
          const one = res.already_exists[0];
          const label = `${one.symbol}${one.name ? ` ${one.name}` : ""}`;
          toast.info(`${label} 已在 ${one.market} 观察池中`);
        } else {
          toast.info(`所选 ${res.already_exists_count} 只标的均已在观察池中`, {
            description:
              res.invalid_count > 0 ? `另有 ${res.invalid_count} 只代码无效已忽略` : undefined,
          });
        }
      }

      if (res.invalid_count > 0 && res.added_count > 0) {
        toast.warning(`${res.invalid_count} 只代码格式无效未添加`, {
          description: res.invalid.map((x) => x.symbol).join(" · "),
        });
      }

      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const handleRemoveWatchlist = async (sym: string) => {
    setRemovingSymbol(sym);
    try {
      const res = await api.removeWatchlistSymbol(sym);
      const label = `${res.symbol}${res.name ? ` ${res.name}` : ""}`;
      setSelectedSymbols((prev) => prev.filter((s) => s !== sym));
      toast.success(`已从 ${res.market} 观察池移除 ${label}`, {
        description: `剩余 ${res.total_count} 只标的`,
      });
      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setRemovingSymbol(null);
    }
  };

  const handleBatchRemoveWatchlist = async () => {
    if (selectedSymbols.length === 0) return;
    setActionBusy("watch_batch_remove");
    try {
      const res = await api.batchRemoveWatchlist(selectedSymbols);
      setSelectedSymbols([]);
      setConfirmBatchDelete(false);
      if (res.removed_count > 0) {
        const preview = res.removed
          .slice(0, 4)
          .map((x) => x.symbol)
          .join(" · ");
        toast.success(`已批量移除 ${res.removed_count} 只观察标的`, {
          description: `${preview}${res.removed.length > 4 ? " 等" : ""} · 剩余 ${res.total_count} 只`,
        });
      } else {
        toast.info("所选标的已不在观察池中");
      }
      await fetchOnce();
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const toggleSelectSymbol = (sym: string) => {
    setConfirmBatchDelete(false);
    setSelectedSymbols((prev) =>
      prev.includes(sym) ? prev.filter((s) => s !== sym) : [...prev, sym]
    );
  };

  const toggleManageMode = () => {
    setConfirmBatchDelete(false);
    setManageMode((prev) => {
      if (prev) setSelectedSymbols([]);
      return !prev;
    });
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

  const strategyDisplayByName = useMemo(() => {
    const map: Record<string, string> = { cairn_self_test: "通道联调测试" };
    for (const [stype, meta] of Object.entries(strategyMetaByType)) {
      if (meta.display_name) map[stype] = meta.display_name;
    }
    for (const st of snapshot?.strategies ?? []) {
      const disp = strategyMetaByType[st.type]?.display_name;
      if (disp) map[st.name] = disp;
    }
    return map;
  }, [strategyMetaByType, snapshot?.strategies]);

  const resolveConfiguredStrategyForSignal = (
    sig: SignalLogRecord
  ): ConfiguredStrategy | undefined => {
    const configured = snapshot?.strategies ?? [];
    const exactByName = configured.find((st) => st.name === sig.strategy);
    if (exactByName) return exactByName;

    const byType = configured.filter((st) => st.type === sig.strategy);
    if (byType.length === 0) return undefined;

    const targetSym = sig.symbol.trim().toUpperCase();
    const score = (st: ConfiguredStrategy): number => {
      let s = 0;
      if (st.symbols.some((sym) => sym.trim().toUpperCase() === targetSym)) s += 4;
      if (st.period === sig.period) s += 2;
      if (st.enabled) s += 1;
      return s;
    };
    return [...byType].sort((a, b) => score(b) - score(a))[0];
  };

  const buildSignalBacktestPreset = (sig: SignalLogRecord): WorkbenchPreset => {
    const matched = resolveConfiguredStrategyForSignal(sig);
    const candidateType = matched?.type ?? sig.strategy;
    const isKnownBuiltin =
      strategyBuiltins.length === 0
        ? Boolean(matched)
        : Boolean(strategyMetaByType[candidateType]);

    return {
      symbol: sig.symbol,
      period: sig.period || matched?.period || "day",
      strategyType: isKnownBuiltin ? candidateType : undefined,
      params: isKnownBuiltin ? normalizeStrategyParams(matched?.params) : undefined,
      focusTime: toUnixSeconds(sig.bar_ts),
    };
  };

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

  const filteredGroupedWatchlist = useMemo(() => {
    const q = watchFilter.trim().toLowerCase();
    const out: Record<"HK" | "US" | "CN", MonitorSnapshot["watchlist"]> = { HK: [], US: [], CN: [] };
    for (const mkt of ["HK", "US", "CN"] as const) {
      const allItems = groupedWatchlist[mkt] ?? [];
      out[mkt] = q
        ? allItems.filter(
            (w) =>
              w.symbol.toLowerCase().includes(q) ||
              (w.name || "").toLowerCase().includes(q)
          )
        : allItems;
    }
    return out;
  }, [groupedWatchlist, watchFilter]);

  const visibleWatchlistItems = useMemo(
    () => [
      ...filteredGroupedWatchlist.HK,
      ...filteredGroupedWatchlist.US,
      ...filteredGroupedWatchlist.CN,
    ],
    [filteredGroupedWatchlist]
  );

  const selectedSet = useMemo(() => new Set(selectedSymbols), [selectedSymbols]);

  // Keep selectedSymbols pruned if watchlist updates externally (e.g. CLI/Feishu removal)
  useEffect(() => {
    if (!snapshot || selectedSymbols.length === 0) return;
    const activeSyms = new Set(snapshot.watchlist.map((w) => w.symbol));
    setSelectedSymbols((prev) => {
      const next = prev.filter((s) => activeSyms.has(s));
      return next.length === prev.length ? prev : next;
    });
  }, [snapshot]);

  const selectedBreakdown = useMemo(() => {
    const counts = { HK: 0, US: 0, CN: 0 };
    for (const item of snapshot?.watchlist ?? []) {
      if (selectedSet.has(item.symbol) && item.market in counts) {
        counts[item.market as "HK" | "US" | "CN"] += 1;
      }
    }
    return counts;
  }, [snapshot, selectedSet]);

  const uncachedVisibleSymbols = useMemo(
    () => visibleWatchlistItems.filter((w) => !w.cached_period).map((w) => w.symbol),
    [visibleWatchlistItems]
  );

  const strategyStats = useMemo(() => {
    const all = snapshot?.strategies ?? [];
    let enabled = 0;
    let d1 = 0;
    let intraday = 0;
    for (const st of all) {
      if (st.enabled) enabled += 1;
      if (st.period === "day") d1 += 1;
      else intraday += 1;
    }
    return { total: all.length, enabled, disabled: all.length - enabled, d1, intraday };
  }, [snapshot?.strategies]);

  const filteredStrategies = useMemo(() => {
    const all = snapshot?.strategies ?? [];
    const q = strategySearch.trim().toLowerCase();
    return all.filter((st) => {
      if (strategyPeriodFilter === "D1" && st.period !== "day") return false;
      if (strategyPeriodFilter === "INTRADAY" && st.period === "day") return false;
      if (strategyStatusFilter === "ENABLED" && !st.enabled) return false;
      if (strategyStatusFilter === "DISABLED" && st.enabled) return false;
      if (!q) return true;
      const displayName = (strategyMetaByType[st.type]?.display_name ?? st.type).toLowerCase();
      if (st.name.toLowerCase().includes(q) || st.type.toLowerCase().includes(q) || displayName.includes(q)) {
        return true;
      }
      return st.symbols.some((sym) => {
        const symName = (mergedSymbolNames[sym.toUpperCase()] ?? "").toLowerCase();
        return sym.toLowerCase().includes(q) || symName.includes(q);
      });
    });
  }, [
    snapshot?.strategies,
    strategySearch,
    strategyPeriodFilter,
    strategyStatusFilter,
    strategyMetaByType,
    mergedSymbolNames,
  ]);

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
          <Alert tone="warning" compact>
            检测到外部监控进程（来源: {externalMon.source} · PID {externalMon.pid} · 模式 {externalMon.mode}）已占用账号唯一行情 WebSocket，本看板自动切换为只读实时观测模式。
          </Alert>
        )}
      </div>

      {/* Collapsible Watchlist Bar (Default collapsed: background sync already covers cached 1m corpus + enabled strategies) */}
      <details className="group rounded-xl border border-slate-800/80 bg-[#0d1424]/95">
        <summary className="list-none [&::-webkit-details-marker]:hidden cursor-pointer select-none px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 hover:bg-slate-900/40 rounded-xl transition">
          <div className="flex flex-wrap items-center gap-2 min-w-0">
            <ChevronRight className="w-3.5 h-3.5 text-slate-400 transition-transform group-open:rotate-90 shrink-0" />
            <Bookmark className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
            <span className="text-xs font-semibold text-slate-200 shrink-0">三地自选观察池</span>
            <span className="px-2 py-0.5 rounded-full border border-slate-700/80 bg-slate-900/80 text-[10px] font-mono-num text-slate-300 shrink-0">
              {(snapshot?.watchlist ?? []).length} 只
              {(snapshot?.watchlist ?? []).length > 0 &&
                ` · HK ${groupedWatchlist.HK.length} · US ${groupedWatchlist.US.length} · CN ${groupedWatchlist.CN.length}`}
            </span>
            {(snapshot?.watchlist ?? []).length > 0 && (
              <div className="hidden sm:flex items-center gap-1.5 min-w-0">
                {(snapshot?.watchlist ?? []).slice(0, 4).map((w) => (
                  <span
                    key={w.symbol}
                    className="inline-flex items-center gap-1 rounded border border-slate-800 bg-slate-900/75 px-1.5 py-0.5 text-[10px] font-mono-num text-slate-300"
                  >
                    <span className="text-slate-100">{w.symbol}</span>
                    {w.latest_close !== null && (
                      <span className="text-slate-400">{w.latest_close.toFixed(3)}</span>
                    )}
                  </span>
                ))}
                {(snapshot?.watchlist ?? []).length > 4 && (
                  <span className="text-[10px] text-slate-500 font-mono-num">
                    +{(snapshot?.watchlist ?? []).length - 4}
                  </span>
                )}
              </div>
            )}
          </div>
          <div className="flex items-center gap-2 text-[11px] text-slate-400 shrink-0">
            <span className="hidden md:inline text-slate-500">
              后台同步已默认覆盖全量已缓存 1m 语料与启用策略标的
            </span>
            <span className="text-cyan-400/90 group-open:hidden">展开管理</span>
            <span className="text-slate-400 hidden group-open:inline">收起</span>
          </div>
        </summary>

        <div className="border-t border-slate-800/80 px-4 py-3 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2.5">
            <div className="flex flex-wrap items-center gap-2 flex-1 min-w-[260px]">
              <SymbolMultiInput
                className="flex-1 min-w-[240px] max-w-xl"
                symbols={newWatchSymbols}
                symbolNames={{ ...symbolNames, ...pendingWatchNames }}
                onChange={setNewWatchSymbols}
                onResolveName={(sym, name) => {
                  setPendingWatchNames((prev) => ({ ...prev, [sym]: name }));
                  onResolveSymbolName?.(sym, name);
                }}
                onCatalogSynced={onDataChanged}
                placeholder="搜索并多选添加自选标的，如 工业富联 / NVDA / 腾讯（与 CLI/飞书 /watch 同步）"
              />
              <button
                type="button"
                disabled={actionBusy === "watch_add" || newWatchSymbols.length === 0}
                onClick={() => void handleBatchAddWatchlist()}
                className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-45 transition cursor-pointer shrink-0"
              >
                {actionBusy === "watch_add" ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Plus className="w-3.5 h-3.5" />
                )}
                {newWatchSymbols.length > 1
                  ? `批量添加 (${newWatchSymbols.length})`
                  : "添加到观察池"}
              </button>
            </div>

            <div className="flex items-center gap-2 shrink-0">
              <div className="relative w-48">
                <Search className="w-3.5 h-3.5 text-slate-500 pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2" />
                <input
                  type="text"
                  value={watchFilter}
                  onChange={(e) => setWatchFilter(e.target.value)}
                  placeholder="筛选自选标的或名称..."
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 pl-8 pr-3 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:border-cyan-500 focus:outline-none"
                />
              </div>
              <button
                type="button"
                onClick={toggleManageMode}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition cursor-pointer ${
                  manageMode
                    ? "border-cyan-500/45 bg-cyan-500/15 text-cyan-200 hover:bg-cyan-500/25"
                    : "border-slate-700 bg-slate-900 text-slate-300 hover:text-slate-100 hover:bg-slate-800"
                }`}
              >
                {manageMode ? <X className="w-3.5 h-3.5" /> : <CheckSquare className="w-3.5 h-3.5" />}
                {manageMode ? "退出管理" : "批量管理"}
              </button>
            </div>
          </div>

          {manageMode && (
            <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-lg border border-cyan-500/25 bg-cyan-500/8 px-3 py-2 text-xs">
              <div className="flex flex-wrap items-center gap-2.5">
                <span className="font-semibold text-cyan-200 font-mono-num">
                  已选 {selectedSymbols.length} 只
                </span>
                {selectedSymbols.length > 0 && (
                  <span className="text-[11px] text-slate-400 font-mono-num">
                    HK {selectedBreakdown.HK} · US {selectedBreakdown.US} · CN {selectedBreakdown.CN}
                  </span>
                )}
                <span className="text-slate-700">|</span>
                <button
                  type="button"
                  onClick={() => {
                    setConfirmBatchDelete(false);
                    const allVisible = visibleWatchlistItems.map((w) => w.symbol);
                    const allSelected =
                      allVisible.length > 0 && allVisible.every((s) => selectedSet.has(s));
                    if (allSelected) {
                      const visibleSet = new Set(allVisible);
                      setSelectedSymbols((prev) => prev.filter((s) => !visibleSet.has(s)));
                    } else {
                      setSelectedSymbols((prev) => Array.from(new Set([...prev, ...allVisible])));
                    }
                  }}
                  className="text-[11px] text-cyan-300 hover:text-cyan-200 cursor-pointer"
                >
                  {visibleWatchlistItems.length > 0 &&
                  visibleWatchlistItems.every((w) => selectedSet.has(w.symbol))
                    ? `取消全选可见 (${visibleWatchlistItems.length})`
                    : `全选当前可见 (${visibleWatchlistItems.length})`}
                </button>
                {uncachedVisibleSymbols.length > 0 && (
                  <>
                    <span className="text-slate-700">·</span>
                    <button
                      type="button"
                      onClick={() => {
                        setConfirmBatchDelete(false);
                        setSelectedSymbols((prev) =>
                          Array.from(new Set([...prev, ...uncachedVisibleSymbols]))
                        );
                      }}
                      className="text-[11px] text-amber-300 hover:text-amber-200 cursor-pointer"
                    >
                      选无缓存 ({uncachedVisibleSymbols.length})
                    </button>
                  </>
                )}
                {selectedSymbols.length > 0 && (
                  <>
                    <span className="text-slate-700">·</span>
                    <button
                      type="button"
                      onClick={() => {
                        setConfirmBatchDelete(false);
                        setSelectedSymbols([]);
                      }}
                      className="text-[11px] text-slate-400 hover:text-slate-200 cursor-pointer"
                    >
                      清空已选
                    </button>
                  </>
                )}
              </div>

              <div className="flex items-center gap-2">
                {confirmBatchDelete && selectedSymbols.length > 0 ? (
                  <>
                    <button
                      type="button"
                      disabled={actionBusy === "watch_batch_remove"}
                      onClick={() => void handleBatchRemoveWatchlist()}
                      className="inline-flex items-center gap-1.5 rounded-lg bg-rose-500/25 border border-rose-500/50 px-3 py-1 text-xs font-semibold text-rose-100 hover:bg-rose-500/35 disabled:opacity-50 transition cursor-pointer"
                    >
                      {actionBusy === "watch_batch_remove" ? (
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      ) : (
                        <Trash2 className="w-3.5 h-3.5" />
                      )}
                      确认移除 {selectedSymbols.length} 只
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmBatchDelete(false)}
                      className="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs text-slate-300 hover:bg-slate-800 cursor-pointer"
                    >
                      取消
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    disabled={selectedSymbols.length === 0 || actionBusy === "watch_batch_remove"}
                    onClick={() => setConfirmBatchDelete(true)}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-rose-500/15 border border-rose-500/35 px-3 py-1 text-xs font-semibold text-rose-200 hover:bg-rose-500/25 disabled:opacity-40 transition cursor-pointer"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                    批量移除 ({selectedSymbols.length})
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Compact 3-Market List Inside Collapsible Panel */}
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
            {(["HK", "US", "CN"] as const).map((mkt) => {
              const allItems = groupedWatchlist[mkt] ?? [];
              const q = watchFilter.trim().toLowerCase();
              const items = filteredGroupedWatchlist[mkt];
              const mktTitle = mkt === "HK" ? "港股 (HK)" : mkt === "US" ? "美股 (US)" : "A 股 (CN · 15m 延迟)";
              const mktSelectedCount = items.filter((w) => selectedSet.has(w.symbol)).length;
              const allMktSelected = items.length > 0 && mktSelectedCount === items.length;
              return (
                <div key={mkt} className="rounded-lg border border-slate-800/80 bg-slate-950/45 p-2.5 space-y-2">
                  <div className="flex items-center justify-between gap-2 pb-1.5 border-b border-slate-800/60">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold shrink-0 ${marketBadgeStyle(mkt)}`}>
                        {mkt}
                      </span>
                      <span className="text-[11px] font-semibold text-slate-200 truncate">{mktTitle}</span>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {manageMode && items.length > 0 && (
                        <button
                          type="button"
                          onClick={() => {
                            setConfirmBatchDelete(false);
                            const mktSyms = items.map((w) => w.symbol);
                            if (allMktSelected) {
                              const mktSet = new Set(mktSyms);
                              setSelectedSymbols((prev) => prev.filter((s) => !mktSet.has(s)));
                            } else {
                              setSelectedSymbols((prev) => Array.from(new Set([...prev, ...mktSyms])));
                            }
                          }}
                          className="text-[10px] font-medium text-cyan-400 hover:text-cyan-300 cursor-pointer"
                        >
                          {allMktSelected ? "取消全选" : "全选"}
                        </button>
                      )}
                      <span className="text-[10px] text-slate-500 font-mono-num">
                        {q ? `${items.length}/${allItems.length}` : `${allItems.length} 只`}
                      </span>
                    </div>
                  </div>

                  <div className="space-y-1.5 max-h-[220px] overflow-y-auto pr-0.5">
                    {items.length === 0 ? (
                      <p className="text-[11px] text-slate-500 py-2 text-center">
                        {q ? "无匹配标的" : "暂无自选"}
                      </p>
                    ) : (
                      items.map((w) => {
                        const isDeleting = removingSymbol === w.symbol;
                        const isChecked = selectedSet.has(w.symbol);
                        return (
                          <div
                            key={w.symbol}
                            onClick={manageMode ? () => toggleSelectSymbol(w.symbol) : undefined}
                            className={`group/item rounded-md border px-2.5 py-1.5 flex items-center justify-between gap-2 transition ${
                              manageMode ? "cursor-pointer select-none" : ""
                            } ${
                              manageMode && isChecked
                                ? "border-cyan-500/45 bg-cyan-500/10"
                                : "border-slate-800/70 bg-slate-900/55 hover:border-slate-700"
                            }`}
                          >
                            <div className="flex items-center gap-2 min-w-0">
                              {manageMode && (
                                <span
                                  className={`inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded border transition ${
                                    isChecked
                                      ? "border-cyan-400 bg-cyan-500/25 text-cyan-200"
                                      : "border-slate-600 bg-slate-950/70"
                                  }`}
                                >
                                  {isChecked && <Check className="w-2.5 h-2.5" />}
                                </span>
                              )}
                              <div className="min-w-0">
                                <div className="flex items-center gap-1.5 min-w-0">
                                  {w.name ? (
                                    <>
                                      <span className="text-xs font-semibold text-slate-100 truncate" title={w.name}>
                                        {w.name}
                                      </span>
                                      <span className="font-mono-num text-[11px] text-slate-400 shrink-0">
                                        {w.symbol}
                                      </span>
                                    </>
                                  ) : (
                                    <span className="font-mono-num text-xs font-semibold text-slate-100 shrink-0">
                                      {w.symbol}
                                    </span>
                                  )}
                                  {w.cn_hard_locked && (
                                    <span className="text-[9px] px-1 rounded bg-amber-500/10 text-amber-300 border border-amber-500/25 shrink-0">
                                      只读
                                    </span>
                                  )}
                                </div>
                                <div className="text-[10px] text-slate-500 font-mono-num truncate">
                                  {w.cached_period
                                    ? `${w.cached_period} · ${w.bar_count.toLocaleString()} bars · ${formatIsoShort(w.latest_bar_ts)}`
                                    : "尚未同步本地缓存"}
                                </div>
                              </div>
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0">
                              <span className="font-mono-num text-xs font-semibold text-slate-100">
                                {w.latest_close !== null ? w.latest_close.toFixed(3) : "—"}
                              </span>
                              {w.cached_period && (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onInspectSignal({
                                      symbol: w.symbol,
                                      period: w.cached_period as Period,
                                    });
                                  }}
                                  className="text-[10px] text-cyan-400 hover:text-cyan-300 inline-flex items-center cursor-pointer"
                                  title="打开 K 线图"
                                >
                                  看图<ArrowUpRight className="w-2.5 h-2.5" />
                                </button>
                              )}
                              {!manageMode && (
                                <button
                                  type="button"
                                  disabled={isDeleting}
                                  onClick={() => void handleRemoveWatchlist(w.symbol)}
                                  title={`从观察池移除 ${w.symbol}`}
                                  aria-label={`移除 ${w.symbol}`}
                                  className="p-1 rounded text-slate-500 hover:text-rose-300 hover:bg-rose-500/15 opacity-70 group-hover/item:opacity-100 disabled:opacity-40 transition cursor-pointer"
                                >
                                  {isDeleting ? (
                                    <Loader2 className="w-3 h-3 animate-spin text-rose-400" />
                                  ) : (
                                    <Trash2 className="w-3 h-3" />
                                  )}
                                </button>
                              )}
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
        </div>
      </details>

      {/* Dynamic Monitor Strategies & Post-Close Macro Signal Control (SQLite CRUD) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Radio className="w-4 h-4 text-cyan-400" />
            <h3 id={strategyTableHeadingId} className="text-sm font-semibold text-slate-100">
              监控策略与推送渠道
            </h3>
            <span className="px-2 py-0.5 rounded-full border border-slate-700/80 bg-slate-900/80 text-[10px] font-mono-num text-slate-300">
              共 {strategyStats.total} · 启用 {strategyStats.enabled}
              {strategyStats.total > 0 && ` · D1 ${strategyStats.d1} · 盘中 ${strategyStats.intraday}`}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {/* Global Outbound Notification Channel Checkboxes */}
            <div className="inline-flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/80 px-2.5 py-1 text-[11px]">
              <span className="text-slate-400">推送渠道:</span>
              {(snapshot?.channels ?? []).map((ch) => (
                <label
                  key={ch.key}
                  className={`inline-flex items-center gap-1 select-none ${
                    channelBusyKey === ch.key ? "opacity-50 cursor-wait" : "cursor-pointer"
                  } ${ch.ready ? "text-slate-200" : "text-slate-500"}`}
                  title={`${ch.label} · ${ch.render_format} · ${ch.summary}`}
                >
                  <input
                    type="checkbox"
                    checked={ch.enabled}
                    disabled={channelBusyKey === ch.key}
                    onChange={(e) => void handleToggleChannel(ch.key, e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-950 accent-cyan-400 cursor-pointer"
                  />
                  <span>{CHANNEL_LABELS[ch.key] ?? ch.label}</span>
                  {!ch.ready && <span className="text-[10px] text-amber-400">(未就绪)</span>}
                </label>
              ))}
            </div>
            <button
              type="button"
              onClick={openNewStrategyEditor}
              className="inline-flex items-center gap-1 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-2.5 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/30 transition cursor-pointer"
            >
              <Plus className="w-3.5 h-3.5" />
              新增策略
            </button>
          </div>
        </div>

        {/* Compact Filter & Search Toolbar for Strategies */}
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex items-center rounded-lg border border-slate-800 bg-slate-900/70 p-0.5">
              {(
                [
                  { id: "ALL", label: `全部 (${strategyStats.total})` },
                  { id: "D1", label: `D1 盘后 (${strategyStats.d1})` },
                  { id: "INTRADAY", label: `盘中实时 (${strategyStats.intraday})` },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setStrategyPeriodFilter(tab.id)}
                  className={`px-2 py-1 rounded-md font-medium transition cursor-pointer ${
                    strategyPeriodFilter === tab.id
                      ? "bg-cyan-500/20 text-cyan-200"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>

            <div className="inline-flex items-center rounded-lg border border-slate-800 bg-slate-900/70 p-0.5">
              {(
                [
                  { id: "ALL", label: "全部状态" },
                  { id: "ENABLED", label: `已启用 (${strategyStats.enabled})` },
                  { id: "DISABLED", label: `已停用 (${strategyStats.disabled})` },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setStrategyStatusFilter(tab.id)}
                  className={`px-2 py-1 rounded-md font-medium transition cursor-pointer ${
                    strategyStatusFilter === tab.id
                      ? "bg-slate-800 text-slate-100"
                      : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>

          <div className="flex items-center gap-2">
            {(strategySearch.trim() || strategyPeriodFilter !== "ALL" || strategyStatusFilter !== "ALL") && (
              <span className="text-slate-500 font-mono-num">
                显示 {filteredStrategies.length} / {strategyStats.total}
              </span>
            )}
            <div className="relative w-56">
              <Search className="w-3.5 h-3.5 text-slate-500 pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                type="text"
                value={strategySearch}
                onChange={(e) => setStrategySearch(e.target.value)}
                placeholder="搜索策略名、类型或标的..."
                className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 pl-8 pr-7 py-1 text-xs text-slate-100 placeholder:text-slate-500 focus:border-cyan-500 focus:outline-none"
              />
              {strategySearch && (
                <button
                  type="button"
                  onClick={() => setStrategySearch("")}
                  aria-label="清空策略搜索"
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-500 hover:text-slate-200 cursor-pointer"
                >
                  <X className="w-3 h-3" />
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Inline Create / Edit Strategy Form */}
        {editingStrategy && (
          <div className="rounded-lg border border-cyan-500/35 bg-slate-900/80 p-3.5 space-y-3">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-cyan-200">
                {editingStrategy.isNew ? "新增监控策略" : `编辑监控策略 · ${editingStrategy.name}`}
              </div>
              <button
                type="button"
                onClick={() => setEditingStrategy(null)}
                className="text-slate-400 hover:text-slate-200 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5 text-xs">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">策略实例名（唯一）</label>
                <input
                  type="text"
                  disabled={!editingStrategy.isNew}
                  value={editingStrategy.name}
                  onChange={(e) => setEditingStrategy({ ...editingStrategy, name: e.target.value })}
                  className="w-full min-h-[34px] rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 font-mono-num text-slate-100 focus:border-cyan-500/80 focus:outline-none disabled:opacity-60"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">策略类型</label>
                <StrategySelect
                  value={editingStrategy.type}
                  strategies={strategyTypeChoices}
                  onChange={(nextType) => {
                    const meta = strategyBuiltins.find((b) => b.type === nextType);
                    setEditingStrategy({
                      ...editingStrategy,
                      type: nextType,
                      period:
                        nextType.includes("macro") || nextType === "etf_flow_regime"
                          ? "day"
                          : editingStrategy.period,
                      params: buildStrategyParamDefaults(meta?.params ?? []),
                    });
                  }}
                  recentCompact
                  buttonClassName="px-2.5 py-1.5"
                  ariaLabel="策略类型"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">运行周期</label>
                <Select
                  value={editingStrategy.period}
                  options={STRATEGY_PERIOD_OPTIONS}
                  onChange={(v) => setEditingStrategy({ ...editingStrategy, period: v })}
                  buttonClassName="px-2.5 py-1.5 font-mono-num"
                  ariaLabel="运行周期"
                />
              </div>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-xs">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  监听标的（支持搜索自动补全与多选）
                </label>
                <SymbolMultiInput
                  symbols={editingStrategy.symbols}
                  symbolNames={mergedSymbolNames}
                  onChange={(syms) => setEditingStrategy({ ...editingStrategy, symbols: syms })}
                  onResolveName={(sym, name) => {
                    onResolveSymbolName?.(sym, name);
                  }}
                  placeholder="搜索代码或名称多选添加，如 创业板ETF / 159915.SZ / NVDA"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">策略参数配置</label>
                {(() => {
                  const specs = editingStrategyMeta?.params ?? [];
                  const customCount = countCustomizedParams(specs, editingStrategy.params);
                  const previewChips = specs
                    .filter((sp) => {
                      if (customCount === 0) return true;
                      const v = editingStrategy.params[sp.name] ?? sp.default;
                      return Math.abs(v - sp.default) > 1e-9;
                    })
                    .slice(0, 3);
                  return (
                    <button
                      type="button"
                      onClick={() => setParamsModalOpen(true)}
                      disabled={!editingStrategyMeta || specs.length === 0}
                      className="w-full min-h-[34px] flex items-center justify-between gap-2 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-left text-xs text-slate-200 hover:border-cyan-500/60 hover:bg-slate-900 disabled:opacity-50 transition cursor-pointer"
                    >
                      <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                        <SlidersHorizontal className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
                        <span className="font-medium text-slate-100 shrink-0">
                          {specs.length === 0
                            ? "无额外参数"
                            : customCount > 0
                            ? `已自定义 ${customCount} / ${specs.length} 项`
                            : `默认参数（共 ${specs.length} 项）`}
                        </span>
                        {previewChips.map((sp) => {
                          const val = editingStrategy.params[sp.name] ?? sp.default;
                          return (
                            <span
                              key={sp.name}
                              className="hidden sm:inline-flex items-center rounded-full bg-slate-800/90 border border-slate-700/80 px-2 py-0.5 text-[10px] text-slate-300 font-mono-num"
                            >
                              {sp.label}: {val}
                            </span>
                          );
                        })}
                      </div>
                      <span className="text-[11px] text-cyan-300 shrink-0">配置 ↗</span>
                    </button>
                  );
                })()}
              </div>
            </div>
            <StrategyParamsModal
              open={paramsModalOpen}
              strategy={editingStrategyMeta}
              values={editingStrategy.params}
              onClose={() => setParamsModalOpen(false)}
              onApply={(nextParams) =>
                setEditingStrategy((prev) => (prev ? { ...prev, params: nextParams } : prev))
              }
            />
            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-300">
                <span className="text-slate-400">指定推送渠道（都不勾则跟随全局）:</span>
                {(["feishu", "weixin", "macos"] as const).map((ck) => {
                  const checked = editingStrategy.channels.includes(ck);
                  return (
                    <label key={ck} className="inline-flex items-center gap-1 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(e) => {
                          const next = e.target.checked
                            ? [...editingStrategy.channels, ck]
                            : editingStrategy.channels.filter((x) => x !== ck);
                          setEditingStrategy({ ...editingStrategy, channels: next });
                        }}
                        className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-950 accent-cyan-400 cursor-pointer"
                      />
                      <span>{CHANNEL_LABELS[ck]}</span>
                    </label>
                  );
                })}
                <label className="inline-flex items-center gap-1 cursor-pointer select-none pl-2 border-l border-slate-700">
                  <input
                    type="checkbox"
                    checked={editingStrategy.buyOnly}
                    onChange={(e) => setEditingStrategy({ ...editingStrategy, buyOnly: e.target.checked })}
                    className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-950 accent-emerald-400 cursor-pointer"
                  />
                  <span>仅推买入/加仓</span>
                </label>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setEditingStrategy(null)}
                  className="rounded-md border border-slate-700 px-3 py-1.5 text-xs text-slate-300 cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={strategySaving}
                  onClick={() => void handleSaveStrategy()}
                  className="inline-flex items-center gap-1.5 rounded-md bg-gradient-to-r from-cyan-500 to-emerald-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 disabled:opacity-50 cursor-pointer"
                >
                  {strategySaving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                  保存策略
                </button>
              </div>
            </div>
            {(() => {
              const scopedFeishuTargets = (snapshot?.feishu_targets ?? []).filter((t) => !t.receive_all);
              const feishuIncluded =
                editingStrategy.channels.length === 0 || editingStrategy.channels.includes("feishu");
              if (scopedFeishuTargets.length === 0 || !feishuIncluded) return null;
              return (
                <div className="flex flex-wrap items-center gap-2 pt-1.5 border-t border-slate-800/70 text-[11px]">
                  <span className="text-slate-400">同时推送到定向飞书群组:</span>
                  {scopedFeishuTargets.map((ft) => {
                    const checked = editingStrategy.feishuTargets.includes(ft.receive_id);
                    return (
                      <label
                        key={ft.receive_id}
                        title={`${ft.name || ft.receive_id} (${ft.receive_id})${ft.enabled ? "" : " · 当前已停用"}`}
                        className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 cursor-pointer select-none transition ${
                          checked
                            ? "border-sky-500/55 bg-sky-500/15 text-sky-200"
                            : "border-slate-800 bg-slate-950/70 text-slate-400 hover:border-slate-700"
                        } ${ft.enabled ? "" : "opacity-55"}`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => {
                            const next = e.target.checked
                              ? [...editingStrategy.feishuTargets, ft.receive_id]
                              : editingStrategy.feishuTargets.filter((x) => x !== ft.receive_id);
                            setEditingStrategy({ ...editingStrategy, feishuTargets: next });
                          }}
                          className="h-3 w-3 rounded accent-sky-400 cursor-pointer"
                        />
                        <span>{ft.name || ft.receive_id_hint}</span>
                      </label>
                    );
                  })}
                  <span className="text-[10px] text-slate-500">
                    （默认私聊已接收全部策略；可在「系统连接」增删群组）
                  </span>
                </div>
              );
            })()}
          </div>
        )}

        {/* Compact Strategy Table with Expandable Parameter Details */}
        <div
          tabIndex={0}
          role="region"
          aria-labelledby={strategyTableHeadingId}
          className="overflow-auto max-h-[min(420px,55vh)] rounded-lg border border-slate-800/80 focus:outline-none focus:ring-1 focus:ring-cyan-500/50"
        >
          <table className="w-full text-left text-xs border-separate border-spacing-0">
            <thead className="sticky top-0 z-10 bg-[#0d1424]/95 backdrop-blur text-[11px] text-slate-400">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800/90 whitespace-nowrap">
                  策略名称 / 实例
                </th>
                <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800/90 whitespace-nowrap">
                  周期
                </th>
                <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800/90 whitespace-nowrap">
                  监听标的
                </th>
                <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800/90 whitespace-nowrap">
                  推送渠道
                </th>
                <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800/90 whitespace-nowrap">
                  参数
                </th>
                <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800/90 text-right whitespace-nowrap">
                  状态 / 操作
                </th>
              </tr>
            </thead>
            <tbody>
              {filteredStrategies.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-4 py-8 text-center text-slate-500">
                    {(snapshot?.strategies ?? []).length === 0
                      ? "暂无监控策略，点击右上角「新增策略」创建"
                      : "没有符合筛选条件的策略"}
                  </td>
                </tr>
              ) : (
                filteredStrategies.map((st) => {
                  const isD1 = st.period === "day";
                  const chList = st.channels ?? [];
                  const meta = strategyMetaByType[st.type];
                  const displayName = meta?.display_name ?? st.type;
                  const specs = meta?.params ?? [];
                  const paramEntries = Object.entries(st.params ?? {});
                  const customCount = specs.length > 0 ? countCustomizedParams(specs, st.params ?? {}) : 0;
                  const isExpanded = Boolean(expandedStrategies[st.name]);
                  const visibleSyms = st.symbols.slice(0, 3);
                  const extraSymCount = Math.max(0, st.symbols.length - visibleSyms.length);
                  const specByName = new Map(specs.map((sp) => [sp.name, sp]));

                  return (
                    <Fragment key={st.name}>
                      <tr
                        onClick={() => toggleStrategyExpanded(st.name)}
                        className={`cursor-pointer transition hover:bg-slate-800/40 ${
                          st.enabled ? "" : "opacity-55"
                        } ${isExpanded ? "bg-slate-900/75" : ""}`}
                      >
                        <th
                          scope="row"
                          className="px-3 py-2 border-b border-slate-800/60 font-normal align-middle"
                        >
                          <div className="flex items-center gap-2 min-w-[180px] max-w-[280px]">
                            <button
                              type="button"
                              aria-expanded={isExpanded}
                              aria-label={`${isExpanded ? "收起" : "展开"} ${st.name} 详情`}
                              onClick={(e) => {
                                e.stopPropagation();
                                toggleStrategyExpanded(st.name);
                              }}
                              className="p-0.5 rounded text-slate-400 hover:text-cyan-300 shrink-0 cursor-pointer"
                            >
                              {isExpanded ? (
                                <ChevronDown className="w-3.5 h-3.5" />
                              ) : (
                                <ChevronRight className="w-3.5 h-3.5" />
                              )}
                            </button>
                            <div className="min-w-0">
                              <div className="text-xs font-semibold text-slate-100 truncate" title={displayName}>
                                {displayName}
                              </div>
                              <div className="text-[10px] text-slate-400 font-mono-num truncate" title={st.name}>
                                {st.name}
                              </div>
                            </div>
                          </div>
                        </th>

                        <td className="px-2.5 py-2 border-b border-slate-800/60 whitespace-nowrap align-middle">
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-medium border ${
                              isD1
                                ? "bg-cyan-500/15 text-cyan-300 border-cyan-500/30"
                                : "bg-indigo-500/15 text-indigo-200 border-indigo-500/30"
                            }`}
                          >
                            {isD1 ? "D1 盘后" : `${st.period} 盘中`}
                          </span>
                        </td>

                        <td className="px-2.5 py-2 border-b border-slate-800/60 align-middle">
                          <div className="flex items-center gap-1 flex-nowrap min-w-[160px]">
                            {visibleSyms.map((sym) => {
                              const symName = mergedSymbolNames[sym.toUpperCase()] ?? "";
                              return (
                                <button
                                  key={sym}
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onInspectSignal({
                                      symbol: sym,
                                      period: st.period,
                                      strategyType: st.type,
                                      params: normalizeStrategyParams(st.params),
                                    });
                                  }}
                                  title={
                                    symName
                                      ? `${symName} (${sym})（点击带入策略与参数回测复盘）`
                                      : `${sym}（点击带入策略与参数回测复盘）`
                                  }
                                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-slate-950/85 border border-slate-800 hover:border-cyan-500/50 text-[10px] font-mono-num text-slate-200 hover:text-cyan-200 whitespace-nowrap transition cursor-pointer"
                                >
                                  {st.symbols.length === 1 && symName ? (
                                    <>
                                      <span className="font-sans text-slate-100 max-w-[96px] truncate">
                                        {symName}
                                      </span>
                                      <span className="text-slate-400">{sym}</span>
                                    </>
                                  ) : symName ? (
                                    <span className="font-sans max-w-[84px] truncate">{symName}</span>
                                  ) : (
                                    <span>{sym}</span>
                                  )}
                                </button>
                              );
                            })}
                            {extraSymCount > 0 && (
                              <span
                                className="px-1.5 py-0.5 rounded bg-slate-900 border border-slate-700/80 text-[10px] font-mono-num text-slate-300 whitespace-nowrap"
                                title={st.symbols.slice(3).join(", ")}
                              >
                                +{extraSymCount}
                              </span>
                            )}
                          </div>
                        </td>

                        <td className="px-2.5 py-2 border-b border-slate-800/60 whitespace-nowrap align-middle">
                          <div className="flex items-center gap-1.5">
                            <span className="text-[11px] text-cyan-300/90">
                              {chList.length > 0 ? chList.map((c) => CHANNEL_LABELS[c] ?? c).join("·") : "跟随全局"}
                            </span>
                            {(() => {
                              const feishuOn = chList.length === 0 || chList.includes("feishu");
                              if (!feishuOn) return null;
                              const matchedGroups = (snapshot?.feishu_targets ?? []).filter(
                                (t) =>
                                  t.enabled &&
                                  !t.is_default &&
                                  (t.receive_all || t.strategies.includes(st.name))
                              );
                              if (matchedGroups.length === 0) return null;
                              return (
                                <span
                                  title={`额外推送飞书群：${matchedGroups.map((g) => g.name || g.receive_id_hint).join("、")}`}
                                  className="px-1.5 py-0.2 rounded bg-sky-500/15 border border-sky-500/35 text-[10px] text-sky-300"
                                >
                                  +{matchedGroups.length}群
                                </span>
                              );
                            })()}
                            {st.buy_only && (
                              <span className="px-1.5 py-0.2 rounded bg-emerald-500/15 border border-emerald-500/30 text-[10px] text-emerald-300">
                                仅买入
                              </span>
                            )}
                          </div>
                        </td>

                        <td className="px-2.5 py-2 border-b border-slate-800/60 whitespace-nowrap align-middle">
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              toggleStrategyExpanded(st.name);
                            }}
                            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[10px] font-mono-num transition cursor-pointer ${
                              isExpanded
                                ? "border-cyan-500/45 bg-cyan-500/15 text-cyan-200"
                                : customCount > 0
                                ? "border-slate-700 bg-slate-900/90 text-slate-200 hover:border-cyan-500/40"
                                : "border-slate-800 bg-slate-950/70 text-slate-400 hover:text-slate-200"
                            }`}
                            title="点击展开或收起策略参数详情"
                          >
                            <SlidersHorizontal className="w-2.5 h-2.5" />
                            {paramEntries.length === 0
                              ? "默认"
                              : customCount > 0
                              ? `已调 ${customCount}/${Math.max(specs.length, paramEntries.length)}`
                              : `${paramEntries.length} 项`}
                          </button>
                        </td>

                        <td
                          className="px-3 py-2 border-b border-slate-800/60 whitespace-nowrap text-right align-middle"
                          onClick={(e) => e.stopPropagation()}
                        >
                          <div className="inline-flex items-center justify-end gap-1">
                            <button
                              type="button"
                              disabled={strategySaving}
                              onClick={() => void handleToggleStrategyEnabled(st)}
                              className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border transition cursor-pointer ${
                                st.enabled
                                  ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35 hover:bg-emerald-500/25"
                                  : "bg-slate-800 text-slate-400 border-slate-700 hover:text-slate-200"
                              }`}
                            >
                              {st.enabled ? "已启用" : "已停用"}
                            </button>
                            <button
                              type="button"
                              onClick={() => openEditStrategyEditor(st)}
                              className="p-1 rounded text-slate-400 hover:text-cyan-300 hover:bg-slate-800 cursor-pointer"
                              title="编辑策略"
                              aria-label={`编辑策略 ${st.name}`}
                            >
                              <Edit3 className="w-3.5 h-3.5" />
                            </button>
                            <button
                              type="button"
                              disabled={strategySaving}
                              onClick={() => void handleDeleteStrategy(st.name)}
                              className="p-1 rounded text-slate-500 hover:text-rose-400 hover:bg-slate-800 cursor-pointer"
                              title="删除策略"
                              aria-label={`删除策略 ${st.name}`}
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        </td>
                      </tr>

                      {isExpanded && (
                        <tr className="bg-slate-950/65">
                          <td colSpan={6} className="px-4 py-2.5 border-b border-slate-800/80">
                            <div className="space-y-2 text-[11px]">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <span className="text-slate-400 shrink-0">全部标的 ({st.symbols.length}):</span>
                                  {st.symbols.map((sym) => {
                                    const symName = mergedSymbolNames[sym.toUpperCase()] ?? "";
                                    return (
                                      <button
                                        key={sym}
                                        type="button"
                                        onClick={() =>
                                          onInspectSignal({
                                            symbol: sym,
                                            period: st.period,
                                            strategyType: st.type,
                                            params: normalizeStrategyParams(st.params),
                                          })
                                        }
                                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-900 border border-slate-700/80 hover:border-cyan-500/50 text-[10px] font-mono-num text-slate-200 hover:text-cyan-200 transition cursor-pointer"
                                      >
                                        {symName ? (
                                          <>
                                            <span className="text-slate-100 font-sans">{symName}</span>
                                            <span className="text-slate-400">{sym}</span>
                                          </>
                                        ) : (
                                          <span>{sym}</span>
                                        )}
                                        <ArrowUpRight className="w-2.5 h-2.5 text-cyan-400/80" />
                                      </button>
                                    );
                                  })}
                                </div>
                                <button
                                  type="button"
                                  onClick={() => openEditStrategyEditor(st)}
                                  className="inline-flex items-center gap-1 text-[11px] text-cyan-400 hover:text-cyan-300 shrink-0 cursor-pointer"
                                >
                                  <SlidersHorizontal className="w-3 h-3" />
                                  编辑参数与标的
                                </button>
                              </div>

                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="text-slate-400 shrink-0">参数快照:</span>
                                {paramEntries.length === 0 ? (
                                  <span className="text-slate-500">使用策略默认参数</span>
                                ) : (
                                  paramEntries.map(([k, v]) => {
                                    const sp = specByName.get(k);
                                    const isCustom =
                                      sp !== undefined && Math.abs(Number(v) - sp.default) > 1e-9;
                                    return (
                                      <span
                                        key={k}
                                        title={sp ? `${sp.label} (${k}) · 默认 ${sp.default}` : k}
                                        className={`px-1.5 py-0.5 rounded border text-[10px] font-mono-num ${
                                          isCustom
                                            ? "bg-cyan-500/10 border-cyan-500/35 text-cyan-200"
                                            : "bg-slate-900/85 border-slate-800 text-slate-400"
                                        }`}
                                      >
                                        {sp ? <span className="font-sans mr-1 text-slate-300">{sp.label}</span> : null}
                                        <span className="text-slate-500">{sp ? "" : `${k}:`}</span>
                                        {String(v)}
                                      </span>
                                    );
                                  })
                                )}
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        {/* Post-Close D1 Macro All-Weather Execution Bar (Lives inside Live Monitor!) */}
        {snapshot?.macro_signal && (
          <div className="rounded-lg border border-cyan-500/25 bg-slate-950/50 p-3 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs">
                <Clock className="w-3.5 h-3.5 text-cyan-400" />
                <span className="font-semibold text-slate-100">宏观全天候（A股 / 美股 / 黄金）· D1 盘后自动巡检</span>
                <span
                  className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                    snapshot.macro_signal.schedule?.loaded
                      ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                      : "bg-slate-800 text-slate-400 border-slate-700"
                  }`}
                >
                  {snapshot.macro_signal.schedule?.loaded
                    ? `工作日 ${String(snapshot.macro_signal.schedule.hour).padStart(2, "0")}:${String(
                        snapshot.macro_signal.schedule.minute
                      ).padStart(2, "0")} 自动巡检`
                    : "未开启定时"}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={macroBusy}
                  onClick={() => void handleRunMacroScan(false)}
                  className="inline-flex items-center gap-1 rounded-md border border-cyan-500/40 bg-cyan-500/15 px-2.5 py-1 text-[11px] font-medium text-cyan-200 hover:bg-cyan-500/25 disabled:opacity-50 cursor-pointer"
                >
                  {macroBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
                  立即巡检
                </button>
                <button
                  type="button"
                  disabled={macroBusy}
                  onClick={() => void handleRunMacroScan(true)}
                  className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2.5 py-1 text-[11px] text-slate-200 hover:border-emerald-500/50 disabled:opacity-50 cursor-pointer"
                >
                  <Send className="w-3 h-3" />
                  发状态快照（测试）
                </button>
                <button
                  type="button"
                  disabled={macroSchedBusy}
                  onClick={() => void handleToggleMacroSchedule(!snapshot.macro_signal?.schedule?.loaded)}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-semibold cursor-pointer ${
                    snapshot.macro_signal.schedule?.loaded
                      ? "border border-amber-500/40 bg-amber-500/15 text-amber-200"
                      : "bg-gradient-to-r from-cyan-500 to-emerald-500 text-slate-950"
                  }`}
                >
                  {macroSchedBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Clock className="w-3 h-3" />}
                  {(() => {
                    const hh = String(snapshot.macro_signal.schedule?.hour ?? 16).padStart(2, "0");
                    const mm = String(snapshot.macro_signal.schedule?.minute ?? 55).padStart(2, "0");
                    return snapshot.macro_signal.schedule?.loaded
                      ? `关闭 ${hh}:${mm} 定时`
                      : `开启工作日 ${hh}:${mm} 定时`;
                  })()}
                </button>
              </div>
            </div>
            {snapshot.macro_signal.last_results.length > 0 && (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2 max-h-[180px] overflow-y-auto pr-0.5">
                {snapshot.macro_signal.last_results.map((r) => (
                  <div
                    key={`${r.strategy ?? "macro"}-${r.symbol}`}
                    className="rounded border border-slate-800/80 bg-slate-900/60 px-2.5 py-1.5 text-[11px] space-y-0.5"
                  >
                    <div className="flex items-center justify-between gap-2 font-mono-num">
                      {(() => {
                        const symName = mergedSymbolNames[r.symbol.toUpperCase()];
                        return symName ? (
                          <span className="inline-flex items-baseline gap-1.5 min-w-0">
                            <span className="font-semibold text-slate-100 font-sans truncate" title={symName}>
                              {symName}
                            </span>
                            <span className="text-[10px] text-slate-400 shrink-0">{r.symbol}</span>
                          </span>
                        ) : (
                          <span className="font-semibold text-slate-100">{r.symbol}</span>
                        );
                      })()}
                      <span className="text-cyan-300 shrink-0">
                        目标仓位 {r.target_weight_pct ?? 0}% · {r.latest_date ?? "-"}
                      </span>
                    </div>
                    {r.last_signal && (
                      <div className="text-slate-400 truncate" title={r.last_signal.reason}>
                        最近真实信号：{r.last_signal.date} {r.last_signal.side} @{r.last_signal.price} · {r.last_signal.reason}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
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
                  filteredSignals.map((sig) => {
                    const symName = mergedSymbolNames[sig.symbol.toUpperCase()];
                    const stratLabel = strategyDisplayByName[sig.strategy];
                    return (
                    <tr key={sig.signal_id} className="hover:bg-slate-800/45 transition">
                      <td className="px-4 py-2.5 text-slate-300 whitespace-nowrap">{formatIsoShort(sig.bar_ts)}</td>
                      <td className="px-4 py-2.5">
                        <div className="flex items-center gap-1.5">
                          <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(sig.market)}`}>
                            {sig.market}
                          </span>
                          <div>
                            {symName ? (
                              <>
                                <div className="font-semibold text-slate-100 font-sans">{symName}</div>
                                <div className="text-[11px] text-slate-500 font-mono-num">{sig.symbol}</div>
                              </>
                            ) : (
                              <div className="font-semibold text-slate-100">{sig.symbol}</div>
                            )}
                          </div>
                        </div>
                      </td>
                      <td className="px-4 py-2.5">
                        {stratLabel && stratLabel !== sig.strategy ? (
                          <div>
                            <div className="font-semibold text-slate-100 font-sans">{stratLabel}</div>
                            <div className="text-[11px] text-slate-500 font-mono-num">{sig.strategy}</div>
                          </div>
                        ) : (
                          <span className="text-slate-300">{sig.strategy}</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`px-2 py-0.5 rounded text-[10px] font-semibold border ${
                            sig.side === "BUY"
                              ? "bg-rose-500/15 text-rose-300 border-rose-500/35"
                              : "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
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
                          onClick={() => onInspectSignal(buildSignalBacktestPreset(sig))}
                          title={
                            stratLabel && stratLabel !== "通道联调测试"
                              ? `带入 ${sig.symbol} · ${stratLabel} 与当前策略参数复盘`
                              : `带入 ${sig.symbol} 到单标的回测复盘`
                          }
                          className="text-cyan-400 hover:text-cyan-300 font-medium cursor-pointer"
                        >
                          K 线复盘 →
                        </button>
                      </td>
                    </tr>
                    );
                  })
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
                        {mergedSymbolNames[ord.symbol.toUpperCase()] ? (
                          <>
                            <div className="font-semibold text-slate-100 font-sans">
                              {mergedSymbolNames[ord.symbol.toUpperCase()]}
                            </div>
                            <div className="text-[11px] text-slate-500 font-mono-num">{ord.symbol}</div>
                          </>
                        ) : (
                          <div className="font-semibold text-slate-100">{ord.symbol}</div>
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
