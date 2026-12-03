import { useEffect, useMemo, useRef, useState } from "react";
import { useInterval } from "ahooks";
import {
  ArrowUpRight,
  CheckCircle2,
  CircleAlert,
  CircleDashed,
  Clock,
  CloudDownload,
  CloudUpload,
  Database,
  Gauge,
  HardDrive,
  Layers,
  Loader2,
  RefreshCw,
  Search,
} from "lucide-react";
import { KlineChart } from "../components/charts/KlineChart";
import { Alert } from "../components/ui/Alert";
import { KpiCard } from "../components/ui/KpiCard";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolMultiInput } from "../components/ui/SymbolInput";
import { CustomDateRangeRow, resolveTimeWindowQuery } from "../components/ui/TimeWindowControls";
import { toast } from "../components/ui/Toast";
import { usePersistedRecord } from "../hooks/usePersistedState";
import { api, formatIsoShort, marketBadgeStyle } from "../lib/api";
import { isValidIsoDate } from "../lib/date";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  AdjustMode,
  AuthStatus,
  BackupStatusResponse,
  BarPoint,
  BarsResponse,
  CacheItem,
  CacheResponse,
  Period,
  QuotaResponse,
  WorkbenchPreset,
} from "../types/api";

const BACKUP_INTERVAL_OPTIONS: SelectOption<string>[] = [
  { value: "1", label: "每 1 小时", hint: "高频" },
  { value: "2", label: "每 2 小时", hint: "高频" },
  { value: "4", label: "每 4 小时", hint: "盘中/盘后" },
  { value: "6", label: "每 6 小时", hint: "推荐" },
  { value: "12", label: "每 12 小时", hint: "早晚各一次" },
  { value: "24", label: "每 24 小时", hint: "每日一次" },
];

function formatBytesHuman(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  let v = bytes;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  while (Math.abs(v) >= 1024 && idx < units.length - 1) {
    v /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(v)} B` : `${v.toFixed(2)} ${units[idx]}`;
}

const EMPTY_BARS: BarPoint[] = [];

const SYNC_PERIOD_OPTIONS: SelectOption<Period>[] = [
  { value: "1m", label: "周期: 1m", hint: "1 分钟" },
  { value: "5m", label: "周期: 5m", hint: "5 分钟" },
  { value: "15m", label: "周期: 15m", hint: "15 分钟" },
  { value: "30m", label: "周期: 30m", hint: "30 分钟" },
  { value: "1h", label: "周期: 1h", hint: "1 小时" },
  { value: "day", label: "周期: day", hint: "日线" },
  { value: "week", label: "周期: week", hint: "周线" },
];

type SyncRangePreset = "7" | "15" | "30" | "90" | "365" | "1095" | "2920" | "custom";

const SYNC_RANGE_OPTIONS: SelectOption<SyncRangePreset>[] = [
  { value: "7", label: "回补 7 天", hint: "短期" },
  { value: "15", label: "回补 15 天", hint: "默认" },
  { value: "30", label: "回补 30 天", hint: "1 个月" },
  { value: "90", label: "回补 90 天", hint: "1 季度" },
  { value: "365", label: "回补 1 年", hint: "365 天" },
  { value: "1095", label: "回补 3 年", hint: "免费/开户上限" },
  { value: "2920", label: "回补 8 年", hint: "≥8万HKD档位" },
  { value: "custom", label: "自定义区间…", hint: "按日期" },
];

interface CacheQuotaViewProps {
  active?: boolean;
  authStatus?: AuthStatus | null;
  cacheData: CacheResponse | null;
  quotaData: QuotaResponse | null;
  symbolNames?: Record<string, string>;
  onJumpBacktest: (preset: WorkbenchPreset) => void;
  onJumpResearch?: (preset: { symbol: string; period?: Period }) => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged?: () => void;
}

const CACHE_PREFS_STORAGE_KEY = "cairn.cache.prefs.v1";

interface CacheViewPrefs {
  syncPeriod: Period;
  syncRange: SyncRangePreset;
  syncStartDate: string;
  syncEndDate: string;
  adjust: AdjustMode;
}

const DEFAULT_CACHE_PREFS: CacheViewPrefs = {
  syncPeriod: "1m",
  syncRange: "15",
  syncStartDate: "",
  syncEndDate: "",
  adjust: "forward",
};

const VALID_SYNC_PERIODS = new Set<Period>(SYNC_PERIOD_OPTIONS.map((o) => o.value));
const VALID_SYNC_RANGES = new Set<SyncRangePreset>(SYNC_RANGE_OPTIONS.map((o) => o.value));

function sanitizeCachePrefs(raw: unknown): Partial<CacheViewPrefs> {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: Partial<CacheViewPrefs> = {};
  if (typeof obj.syncPeriod === "string" && VALID_SYNC_PERIODS.has(obj.syncPeriod as Period)) {
    out.syncPeriod = obj.syncPeriod as Period;
  }
  if (typeof obj.syncRange === "string" && VALID_SYNC_RANGES.has(obj.syncRange as SyncRangePreset)) {
    out.syncRange = obj.syncRange as SyncRangePreset;
  }
  if (obj.syncStartDate === "" || isValidIsoDate(obj.syncStartDate)) {
    out.syncStartDate = obj.syncStartDate;
  }
  if (obj.syncEndDate === "" || isValidIsoDate(obj.syncEndDate)) {
    out.syncEndDate = obj.syncEndDate;
  }
  if (obj.adjust === "forward" || obj.adjust === "none") {
    out.adjust = obj.adjust;
  }
  return out;
}

export function CacheQuotaView({
  active = true,
  authStatus,
  cacheData,
  quotaData,
  symbolNames,
  onJumpBacktest,
  onJumpResearch,
  onResolveSymbolName,
  onDataChanged,
}: CacheQuotaViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("cache"), []);
  const pendingTarget = useRef<{ symbol: string; period?: string } | null>(
    initialQuery.get("symbol")?.trim()
      ? {
          symbol: initialQuery.get("symbol")!.trim().toUpperCase(),
          period: initialQuery.get("period")?.trim() || undefined,
        }
      : null
  );

  const [search, setSearch] = useState(() => initialQuery.get("q") ?? "");
  const [selected, setSelected] = useState<CacheItem | null>(null);
  const { prefs: cachePrefs, setPref: setCachePref, updatePrefs: updateCachePrefs } =
    usePersistedRecord<CacheViewPrefs>(
      CACHE_PREFS_STORAGE_KEY,
      DEFAULT_CACHE_PREFS,
      sanitizeCachePrefs
    );
  const { syncPeriod, syncRange, syncStartDate, syncEndDate, adjust } = cachePrefs;
  const setAdjust = (v: AdjustMode) => setCachePref("adjust", v);
  const setSyncPeriod = (v: Period) => setCachePref("syncPeriod", v);
  const setSyncRange = (v: SyncRangePreset) => setCachePref("syncRange", v);

  useEffect(() => {
    if (initialQuery.has("adjust")) {
      setCachePref(
        "adjust",
        readEnumParam<AdjustMode>(initialQuery, "adjust", ["forward", "none"], "forward")
      );
    }
  }, [initialQuery, setCachePref]);
  const [barsResp, setBarsResp] = useState<BarsResponse | null>(null);
  const [loadingBars, setLoadingBars] = useState(false);

  // Online sync toolbar state
  const [syncSymbols, setSyncSymbols] = useState<string[]>([]);
  const [syncing, setSyncing] = useState(false);
  const [catalogSyncing, setCatalogSyncing] = useState(false);
  const [tushareBusy, setTushareBusy] = useState(false);
  const tushareEnabled = authStatus?.tushare_enabled ?? true;
  const tushareTokenConfigured = authStatus?.tushare_token_configured ?? false;

  const handleToggleTushare = async (nextEnabled: boolean) => {
    setTushareBusy(true);
    try {
      await api.updateTushareConfig(nextEnabled);
      toast.success(
        nextEnabled ? "已启用 Tushare 数据源" : "已停用 Tushare，自动切换 Longbridge 备用模式",
        {
          description: nextEnabled
            ? "日线与深度历史将优先走 Tushare（已持久化至 ~/.cairn/.env）"
            : "后续同步全部走 Longbridge HTTP，并自动通过前复权对比反推除权因子",
        }
      );
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换 Tushare 开关失败");
    } finally {
      setTushareBusy(false);
    }
  };

  // Google Drive incremental backup state (pure rclone + launchd, 0 AI)
  const [backupStatus, setBackupStatus] = useState<BackupStatusResponse | null>(null);
  const [backupLoadingRemote, setBackupLoadingRemote] = useState(false);
  const [backupTriggering, setBackupTriggering] = useState(false);
  const [backupSchedSaving, setBackupSchedSaving] = useState(false);
  const [backupIntervalStr, setBackupIntervalStr] = useState<string>("6");
  const prevBackupRunningRef = useRef<boolean>(false);

  const loadBackupStatus = async (includeRemote = false, notifyCheck = false) => {
    if (includeRemote) setBackupLoadingRemote(true);
    try {
      const st = await api.getBackupStatus(includeRemote);
      setBackupStatus((prev) =>
        includeRemote || !prev
          ? st
          : {
              ...st,
              quota_total_bytes: st.quota_total_bytes ?? prev.quota_total_bytes,
              quota_used_bytes: st.quota_used_bytes ?? prev.quota_used_bytes,
              quota_free_bytes: st.quota_free_bytes ?? prev.quota_free_bytes,
              backup_bytes: st.backup_bytes ?? prev.backup_bytes,
              backup_file_count: st.backup_file_count ?? prev.backup_file_count,
            }
      );
      if (st.schedule?.interval_hours) {
        setBackupIntervalStr(String(st.schedule.interval_hours));
      }
      if (prevBackupRunningRef.current && !st.running) {
        if (st.last_status === "ok") {
          toast.success(
            `Google Drive 增量备份已完成（耗时 ${st.last_duration_seconds ?? 0}s）`,
            { description: `目标：${st.remote} · 全部文件已同步` }
          );
        } else if (st.last_status === "error") {
          toast.error("Google Drive 增量备份失败", {
            description: st.last_error ?? "请查看 ~/.cairn/logs/gdrive-backup.log",
          });
        }
      } else if (notifyCheck && !st.running) {
        const pending = st.pending_files ?? 0;
        if (!st.needs_backup && pending === 0 && st.last_status === "ok") {
          toast.success("检查完成：本地全部数据均已备份至云端", {
            description: `共 ${(st.total_files ?? 0).toLocaleString()} 个文件已同步${
              st.backup_bytes != null ? ` · 云端 ${formatBytesHuman(st.backup_bytes)}` : ""
            }`,
          });
        } else {
          toast.info(`检查完成：检测到 ${pending.toLocaleString()} 个文件待增量备份`, {
            description:
              (st.pending_bytes ?? 0) > 0
                ? `待同步体积约 ${formatBytesHuman(st.pending_bytes)}，点击「立即增量备份」即可上传`
                : "点击「立即增量备份」即可同步至 Google Drive",
          });
        }
      }
      prevBackupRunningRef.current = st.running;
    } catch (err) {
      if (notifyCheck) {
        toast.error(err instanceof Error ? err.message : "检查备份状态失败");
      }
    } finally {
      if (includeRemote) setBackupLoadingRemote(false);
    }
  };

  useEffect(() => {
    void loadBackupStatus(false);
  }, []);

  useInterval(
    () => {
      void loadBackupStatus(false);
    },
    backupStatus?.running ? 1200 : undefined
  );

  const handleRunBackup = async () => {
    setBackupTriggering(true);
    try {
      const res = await api.runBackup({ background: true });
      if (res.status) {
        setBackupStatus((prev) => ({ ...(prev ?? res.status!), ...res.status! }));
        prevBackupRunningRef.current = Boolean(res.status.running);
      }
      if (res.already_running) {
        toast.info(res.message ?? "已有备份任务正在后台运行");
      } else {
        toast.success(res.message ?? "已启动后台增量备份（SQLite WAL 热快照 + Parquet 增量）");
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setBackupTriggering(false);
    }
  };

  const handleToggleBackupSchedule = async (nextEnabled: boolean, nextHours?: number) => {
    const hours = nextHours ?? Number(backupIntervalStr || "6");
    setBackupSchedSaving(true);
    try {
      const res = await api.updateBackupSchedule({
        enabled: nextEnabled,
        interval_hours: hours,
      });
      setBackupStatus((prev) =>
        prev
          ? { ...prev, ...res.status, schedule: res.schedule }
          : { ...res.status, schedule: res.schedule }
      );
      setBackupIntervalStr(String(res.schedule.interval_hours));
      toast.success(
        res.schedule.enabled
          ? `已开启每 ${res.schedule.interval_hours} 小时自动增量备份（macOS launchd · 0 AI）`
          : "已关闭自动定时备份"
      );
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setBackupSchedSaving(false);
    }
  };

  const isMultiYearSync = syncRange === "1095" || syncRange === "2920" || syncRange === "custom";
  const isIntradaySyncPeriod = ["1m", "5m", "15m", "30m", "1h"].includes(syncPeriod);

  const handleSyncCatalog = async () => {
    setCatalogSyncing(true);
    try {
      const res = await api.syncCatalog();
      const parts = Object.entries(res.by_market)
        .map(([k, v]) => `${k} ${v.toLocaleString()}`)
        .join(" · ");
      toast.success(`三地证券目录已更新（共 ${res.total_catalog_size.toLocaleString()} 只）`, {
        description: parts,
      });
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setCatalogSyncing(false);
    }
  };

  const handleSyncNow = async () => {
    const windowQuery = resolveTimeWindowQuery(syncRange, syncStartDate, syncEndDate);
    if (!windowQuery.valid) {
      toast.warning("自定义区间请先选择起始日期");
      return;
    }
    setSyncing(true);
    try {
      const res = await api.syncData({
        symbols: syncSymbols.length > 0 ? syncSymbols : null,
        period: syncPeriod,
        days: windowQuery.days ?? 15,
        start: windowQuery.start,
        end: windowQuery.end,
      });
      const floors = res.reports
        .filter((r) => r.history_floor_date)
        .map((r) => `${r.symbol} (${r.history_floor_date})`)
        .join(" · ");
      toast.success(
        `同步完成：${res.synced_count} 只标的 · 新拉取 ${res.total_fetched_bars.toLocaleString()} 条 K 线`,
        {
          description: floors
            ? `共 ${res.total_api_calls} 次 API 调用 · 已探测历史下限：${floors}`
            : `共 ${res.total_api_calls} 次 API 调用`,
          duration: 5000,
        }
      );
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSyncing(false);
    }
  };

  const items = cacheData?.items ?? [];

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (x) =>
        x.symbol.toLowerCase().includes(q) ||
        x.name.toLowerCase().includes(q) ||
        x.market.toLowerCase().includes(q) ||
        x.period.toLowerCase().includes(q)
    );
  }, [items, search]);

  useEffect(() => {
    if (items.length === 0) return;
    if (pendingTarget.current) {
      const { symbol: wantSym, period: wantPeriod } = pendingTarget.current;
      pendingTarget.current = null;
      const match =
        items.find(
          (x) =>
            x.symbol.toUpperCase() === wantSym && (!wantPeriod || x.period === wantPeriod)
        ) ?? items.find((x) => x.symbol.toUpperCase() === wantSym);
      if (match) {
        setSelected(match);
        return;
      }
    }
    if (!selected) {
      setSelected(items[0]);
    }
  }, [items, selected]);

  useTabQuerySync(
    "cache",
    active,
    {
      symbol: selected?.symbol ?? undefined,
      period: selected?.period ?? undefined,
      adjust: adjust !== "forward" ? adjust : undefined,
      q: search.trim() || undefined,
    },
    (params) => {
      setSearch(params.get("q") ?? "");
      setAdjust(readEnumParam<AdjustMode>(params, "adjust", ["forward", "none"], "forward"));
      const wantSym = params.get("symbol")?.trim().toUpperCase();
      const wantPeriod = params.get("period")?.trim() || undefined;
      if (wantSym) {
        const match =
          items.find(
            (x) =>
              x.symbol.toUpperCase() === wantSym && (!wantPeriod || x.period === wantPeriod)
          ) ?? items.find((x) => x.symbol.toUpperCase() === wantSym);
        if (match) {
          setSelected(match);
        } else {
          pendingTarget.current = { symbol: wantSym, period: wantPeriod };
        }
      }
    }
  );

  const selectedSymbol = selected?.symbol;
  const selectedPeriod = selected?.period;
  const selectedSession = selected?.session;

  useEffect(() => {
    if (!selectedSymbol || !selectedPeriod || !selectedSession) return;
    let cancelled = false;
    setLoadingBars(true);
    api
      .getBars({
        symbol: selectedSymbol,
        period: selectedPeriod,
        session: selectedSession,
        adjust,
        limit: 5000,
      })
      .then((res) => {
        if (!cancelled) setBarsResp(res);
      })
      .catch(() => {
        if (!cancelled) setBarsResp(null);
      })
      .finally(() => {
        if (!cancelled) setLoadingBars(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSymbol, selectedPeriod, selectedSession, adjust]);

  const quotaPct = quotaData
    ? Math.min(100, Math.round((quotaData.used / Math.max(quotaData.budget, 1)) * 100))
    : 0;

  return (
    <div className="space-y-5">
      {/* KPI Summary Row */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3.5">
        <KpiCard
          label="已缓存序列"
          value={String(cacheData?.total_series ?? 0)}
          sublabel="Parquet 不可变原始不复权分区"
          tone="accent"
          icon={<Layers className="w-4 h-4" />}
        />
        <KpiCard
          label="总本地 K 线数"
          value={(cacheData?.total_bars ?? 0).toLocaleString()}
          sublabel="DuckDB 零拷贝并发查询"
          tone="positive"
          icon={<Database className="w-4 h-4" />}
        />
        <KpiCard
          label="磁盘占用"
          value={`${(cacheData?.disk_usage_mb ?? 0).toFixed(2)} MB`}
          sublabel="Zstd 列式压缩"
          tone="neutral"
          icon={<HardDrive className="w-4 h-4" />}
        />
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-4 py-3.5">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              本月免费标的配额 ({quotaData?.month ?? "--"})
            </span>
            <Gauge className="w-4 h-4 text-slate-500" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 font-mono-num">
            <span className={`text-xl font-semibold ${quotaPct > 85 ? "text-rose-400" : "text-emerald-400"}`}>
              {quotaData?.used ?? 0}
            </span>
            <span className="text-xs text-slate-400">
              / {quotaData?.budget ?? 380} 预算（官方上限 {quotaData?.official_cap ?? 400}）
            </span>
          </div>
          <div className="mt-2 h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
            <div
              className={`h-full rounded-full transition-all ${
                quotaPct > 85 ? "bg-rose-500" : quotaPct > 60 ? "bg-amber-400" : "bg-emerald-400"
              }`}
              style={{ width: `${quotaPct}%` }}
            />
          </div>
        </div>
      </div>

      {/* One-Click Online Incremental Sync Toolbar */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CloudDownload className="w-4 h-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">在线增量同步（HTTP 缓存优先）</h3>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label
              className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11px] transition select-none ${
                tushareEnabled && tushareTokenConfigured
                  ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200"
                  : "border-slate-700/80 bg-slate-900/80 text-slate-300"
              } ${tushareBusy ? "opacity-60 cursor-wait" : "cursor-pointer hover:border-cyan-500/50"}`}
              title="勾选：优先用 Tushare 同步日线（省长桥配额）；取消勾选：停用 Tushare，完全走 Longbridge 并自动通过 ForwardAdjust/NoAdjust 反推复权因子"
            >
              <input
                type="checkbox"
                checked={tushareEnabled}
                disabled={tushareBusy}
                onChange={(e) => void handleToggleTushare(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-900 accent-cyan-400 cursor-pointer"
              />
              <span>
                使用 Tushare
                {!tushareEnabled
                  ? "（已关闭 · 纯 Longbridge）"
                  : !tushareTokenConfigured
                  ? "（未配 Token）"
                  : ""}
              </span>
            </label>
            <button
              type="button"
              disabled={catalogSyncing}
              onClick={() => void handleSyncCatalog()}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-700/80 bg-slate-900/80 px-2.5 py-1 text-[11px] text-slate-300 hover:border-cyan-500/50 hover:text-cyan-200 disabled:opacity-50 transition cursor-pointer"
              title="从公开交易所/市场接口拉取港/美/A 三地全市场股票与 ETF 名称目录到本地 SQLite（零 Longbridge 配额）"
            >
              <RefreshCw className={`w-3 h-3 text-cyan-400 ${catalogSyncing ? "animate-spin" : ""}`} />
              {catalogSyncing
                ? "同步三地名称目录中..."
                : (cacheData?.catalog?.total ?? 0) > 0
                ? `三地名称目录 ${(cacheData?.catalog?.total ?? 0).toLocaleString()} 只 · 更新`
                : "初始化三地名称目录（零配额）"}
            </button>
            <span className="text-[11px] text-slate-500">
              留空标的即同步观察池；已命中区间零 API 消耗
            </span>
          </div>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-center">
          <SymbolMultiInput
            className="md:col-span-6"
            symbols={syncSymbols}
            symbolNames={symbolNames}
            onChange={setSyncSymbols}
            onResolveName={onResolveSymbolName}
            onCatalogSynced={onDataChanged}
            placeholder="输入代码或名称如 工业富联、中际旭创、AMD（留空同步观察池）"
          />
          <Select
            className="md:col-span-2"
            buttonClassName="font-mono-num"
            value={syncPeriod}
            options={SYNC_PERIOD_OPTIONS}
            onChange={setSyncPeriod}
            ariaLabel="同步 K 线周期"
          />
          <Select
            className="md:col-span-2"
            buttonClassName="font-mono-num"
            value={syncRange}
            options={SYNC_RANGE_OPTIONS}
            onChange={setSyncRange}
            ariaLabel="同步回补区间"
          />
          <button
            type="button"
            disabled={syncing}
            onClick={() => void handleSyncNow()}
            className="md:col-span-2 inline-flex items-center justify-center gap-1.5 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-3.5 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
          >
            {syncing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <CloudDownload className="w-3.5 h-3.5" />}
            {syncing ? "同步中..." : "一键同步"}
          </button>
        </div>

        <CustomDateRangeRow
          visible={syncRange === "custom"}
          layout="bar"
          label="自定义回补区间"
          allowOpenEnd
          startDate={syncStartDate}
          endDate={syncEndDate}
          onChange={(s, e) => updateCachePrefs({ syncStartDate: s, syncEndDate: e })}
          hint="（结束日期留空默认至最新）"
        />

        {isMultiYearSync && (
          <Alert tone="info" compact>
            {isIntradaySyncPeriod ? (
              <>
                长桥分钟线深度按账户档位分为 <strong className="text-slate-100">3 年</strong>（开户即可）与{" "}
                <strong className="text-slate-100">8 年</strong>（总资产 ≥ 8 万 HKD），触达边界（301600）会自动停靠并记录水位线；大跨度拉取每{" "}
                <span className="font-mono-num text-cyan-300">20,000</span> 根自动落盘支持断点续传。
                {syncPeriod === "1m" && "（1m 多年数据量较大，建议优先指定单标的或选择 5m / 15m / day）"}
              </>
            ) : (
              <>
                日线 / 周线支持跨多年完整回补（港美 A 股历史库存均达 10 年以上），且单次 1,000 根仅需 1~3 次 API 请求。
              </>
            )}
          </Alert>
        )}
      </div>

      {/* Google Drive Cloud Incremental Backup Panel (Pure rclone + launchd, 0 AI) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <CloudUpload className="w-4 h-4 text-emerald-400" />
            <h3 className="text-sm font-semibold text-slate-100">Google Drive 云端增量备份</h3>
            <span className="rounded border border-slate-700/80 bg-slate-900/80 px-2 py-0.5 text-[11px] font-mono-num text-slate-300">
              {backupStatus?.remote ?? "gdrive:cairn-backup"}
            </span>
            {backupStatus?.running ? (
              <span className="inline-flex items-center gap-1 rounded border border-cyan-500/40 bg-cyan-500/10 px-2 py-0.5 text-[11px] text-cyan-300 font-mono-num">
                <Loader2 className="w-3 h-3 animate-spin" />
                同步中 {backupStatus.progress?.percent ?? 0}%
                {backupStatus.progress?.current_label ? ` · ${backupStatus.progress.current_label}` : ""}
              </span>
            ) : !backupStatus?.remote_configured ? (
              <span className="rounded border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-[11px] text-amber-300">
                待配置 rclone
              </span>
            ) : backupStatus.last_status === "error" ? (
              <span className="rounded border border-rose-500/35 bg-rose-500/10 px-2 py-0.5 text-[11px] text-rose-300">
                上次失败 · 需重试
              </span>
            ) : backupStatus.needs_backup ? (
              <span className="inline-flex items-center gap-1 rounded border border-amber-500/35 bg-amber-500/10 px-2 py-0.5 text-[11px] text-amber-200 font-mono-num">
                <CircleAlert className="w-3 h-3 text-amber-400" />
                待增量备份 ({(backupStatus.pending_files ?? 0).toLocaleString()} 文件
                {(backupStatus.pending_bytes ?? 0) > 0
                  ? ` · ${formatBytesHuman(backupStatus.pending_bytes)}`
                  : ""}
                )
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 rounded border border-emerald-500/35 bg-emerald-500/12 px-2 py-0.5 text-[11px] text-emerald-300">
                <CheckCircle2 className="w-3 h-3 text-emerald-400" />
                已全部备份完成
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={backupLoadingRemote || !backupStatus?.remote_configured}
              onClick={() => void loadBackupStatus(true, true)}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-700/80 bg-slate-900/80 px-2.5 py-1 text-[11px] text-slate-300 hover:border-emerald-500/50 hover:text-emerald-200 disabled:opacity-50 transition cursor-pointer"
              title="重新扫描本地文件变更并查询 Google Drive 剩余配额与云端文件数"
            >
              <RefreshCw className={`w-3 h-3 text-emerald-400 ${backupLoadingRemote ? "animate-spin" : ""}`} />
              {backupLoadingRemote ? "检查中..." : "检查变更与云端容量"}
            </button>
            {backupStatus?.remote_configured && !backupStatus.running && !backupStatus.needs_backup && (
              <button
                type="button"
                disabled={backupTriggering}
                onClick={() => void handleRunBackup()}
                className="inline-flex items-center gap-1 rounded-md border border-slate-700/80 bg-slate-900/60 px-2.5 py-1 text-[11px] text-slate-400 hover:border-cyan-500/40 hover:text-cyan-200 disabled:opacity-50 transition cursor-pointer"
                title="即使本地无新增修改，也重新运行 rclone 校验并同步云端"
              >
                <CloudUpload className="w-3 h-3" />
                强制校验同步
              </button>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-center">
          <div className="md:col-span-6 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-300">
            <span>
              本地库：<strong className="font-mono-num text-slate-100">{(backupStatus?.local_data_mb ?? 0).toFixed(1)} MB</strong>
              {backupStatus?.total_files != null && (
                <span className="text-slate-500 font-mono-num">
                  {" "}
                  (已备 {(backupStatus.backed_up_files ?? 0).toLocaleString()}/{backupStatus.total_files.toLocaleString()})
                </span>
              )}
            </span>
            <span>
              上次同步：
              <strong className="font-mono-num text-slate-100">
                {formatIsoShort(backupStatus?.last_finished_at ?? backupStatus?.last_run_at)}
              </strong>
              {backupStatus?.last_duration_seconds != null && (
                <span className="text-slate-400 font-mono-num"> ({backupStatus.last_duration_seconds}s)</span>
              )}
            </span>
            {backupStatus?.quota_free_bytes != null && (
              <span>
                Drive 剩余：
                <strong className="font-mono-num text-emerald-300">
                  {formatBytesHuman(backupStatus.quota_free_bytes)}
                </strong>
                <span className="text-slate-500 font-mono-num"> / {formatBytesHuman(backupStatus.quota_total_bytes)}</span>
              </span>
            )}
            {backupStatus?.backup_bytes != null && (
              <span>
                云端已备：
                <strong className="font-mono-num text-cyan-300">{formatBytesHuman(backupStatus.backup_bytes)}</strong>
                {backupStatus.backup_file_count != null && (
                  <span className="text-slate-500 font-mono-num"> ({backupStatus.backup_file_count.toLocaleString()} 文件)</span>
                )}
              </span>
            )}
          </div>

          <Select
            className="md:col-span-2"
            buttonClassName="font-mono-num"
            value={backupIntervalStr}
            options={BACKUP_INTERVAL_OPTIONS}
            onChange={(val) => {
              setBackupIntervalStr(val);
              if (backupStatus?.schedule?.enabled) {
                void handleToggleBackupSchedule(true, Number(val));
              }
            }}
            ariaLabel="定时备份周期"
          />

          <button
            type="button"
            disabled={backupSchedSaving || !backupStatus?.schedule?.supported}
            onClick={() => void handleToggleBackupSchedule(!backupStatus?.schedule?.enabled)}
            className={`md:col-span-2 inline-flex items-center justify-center gap-1.5 rounded-lg border px-3 py-2 text-xs font-medium transition cursor-pointer disabled:opacity-50 ${
              backupStatus?.schedule?.enabled
                ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-200 hover:bg-emerald-500/20"
                : "border-slate-700/80 bg-slate-900/80 text-slate-300 hover:border-cyan-500/40 hover:text-cyan-200"
            }`}
            title="macOS 原生 launchd 守护进程定时同步，100% 纯脚本、0 AI 消耗"
          >
            {backupSchedSaving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Clock className="w-3.5 h-3.5" />}
            {backupStatus?.schedule?.enabled
              ? `定时已开 (${backupStatus.schedule.interval_hours}h)`
              : "开启定时同步"}
          </button>

          {backupStatus?.running ? (
            <div className="md:col-span-2 inline-flex items-center justify-center gap-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/15 px-3 py-2 text-xs font-semibold text-cyan-200 font-mono-num">
              <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />
              同步中 {backupStatus.progress?.percent ?? 0}%
            </div>
          ) : backupStatus?.needs_backup || !backupStatus?.remote_configured ? (
            <button
              type="button"
              disabled={backupTriggering || !backupStatus?.remote_configured}
              onClick={() => void handleRunBackup()}
              className="md:col-span-2 inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-lg bg-gradient-to-r from-emerald-500 to-teal-500 px-3.5 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
            >
              {backupTriggering ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <CloudUpload className="w-3.5 h-3.5" />
              )}
              立即增量备份
              {(backupStatus?.pending_files ?? 0) > 0 && (
                <span className="rounded bg-slate-950/20 px-1.5 py-0.2 font-mono-num text-[10px]">
                  +{backupStatus?.pending_files}
                </span>
              )}
            </button>
          ) : (
            <div className="md:col-span-2 inline-flex items-center justify-center gap-1.5 rounded-lg border border-emerald-500/35 bg-emerald-500/12 px-3 py-2 text-xs font-semibold text-emerald-300">
              <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" />
              已全部备份完成
            </div>
          )}
        </div>

        {/* Live Progress Panel while backup is actively running */}
        {backupStatus?.running && (
          <div className="rounded-lg border border-cyan-500/30 bg-cyan-950/20 p-3 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex items-center gap-2 min-w-0">
                <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400 shrink-0" />
                <span className="font-medium text-cyan-200 truncate">
                  {backupStatus.progress?.current_label
                    ? `正在同步：${backupStatus.progress.current_label}`
                    : "正在执行云端增量备份..."}
                </span>
                {backupStatus.progress && backupStatus.progress.total_stages > 0 && (
                  <span className="text-[11px] font-mono-num text-cyan-300/80 shrink-0">
                    ({backupStatus.progress.completed_stages}/{backupStatus.progress.total_stages} 阶段)
                  </span>
                )}
              </div>
              <div className="flex items-center gap-3 font-mono-num text-[11px] text-cyan-300 shrink-0">
                {backupStatus.progress?.elapsed_seconds != null && (
                  <span>已耗时 {backupStatus.progress.elapsed_seconds.toFixed(0)}s</span>
                )}
                <span className="font-semibold">{backupStatus.progress?.percent ?? 0}%</span>
              </div>
            </div>
            <div className="h-2 w-full rounded-full bg-slate-800/90 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-cyan-400 to-emerald-400 transition-all duration-300"
                style={{ width: `${Math.max(4, Math.min(100, backupStatus.progress?.percent ?? 5))}%` }}
              />
            </div>
            {backupStatus.progress?.current_detail && (
              <div className="text-[11px] font-mono-num text-slate-300 truncate">
                {backupStatus.progress.current_detail}
              </div>
            )}
            {backupStatus.stages && backupStatus.stages.length > 0 && (
              <div className="flex flex-wrap gap-1.5 pt-0.5">
                {backupStatus.stages.map((st) => (
                  <span
                    key={st.name}
                    className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] ${
                      st.status === "ok"
                        ? "border-emerald-500/35 bg-emerald-500/12 text-emerald-300"
                        : st.status === "running"
                        ? "border-cyan-500/45 bg-cyan-500/15 text-cyan-200"
                        : st.status === "error"
                        ? "border-rose-500/40 bg-rose-500/15 text-rose-300"
                        : "border-slate-800 bg-slate-900/70 text-slate-500"
                    }`}
                  >
                    {st.status === "ok" ? (
                      <CheckCircle2 className="w-3 h-3 text-emerald-400" />
                    ) : st.status === "running" ? (
                      <Loader2 className="w-3 h-3 animate-spin text-cyan-400" />
                    ) : st.status === "error" ? (
                      <CircleAlert className="w-3 h-3 text-rose-400" />
                    ) : (
                      <CircleDashed className="w-3 h-3 text-slate-600" />
                    )}
                    <span>{st.label}</span>
                    {st.duration_seconds != null && (
                      <span className="font-mono-num text-[10px] opacity-80">{st.duration_seconds}s</span>
                    )}
                  </span>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Per-Scope Backup Status Breakdown (Clearly shows what is backed up vs pending!) */}
        {!backupStatus?.running && backupStatus?.stage_diffs && backupStatus.stage_diffs.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-5 gap-2">
            {backupStatus.stage_diffs.map((d) => (
              <div
                key={d.name}
                className={`rounded-lg border px-2.5 py-2 text-[11px] flex flex-col gap-1 min-w-0 ${
                  d.synced
                    ? "border-emerald-500/25 bg-emerald-500/6"
                    : "border-amber-500/35 bg-amber-500/8"
                }`}
              >
                <div className="flex items-center justify-between gap-1.5">
                  <span className="font-medium text-slate-200 truncate">{d.label}</span>
                  {d.synced ? (
                    <span className="inline-flex items-center gap-0.5 text-[10px] text-emerald-400 shrink-0 whitespace-nowrap">
                      <CheckCircle2 className="w-3 h-3" />
                      已备份
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-0.5 text-[10px] text-amber-300 shrink-0 font-mono-num whitespace-nowrap">
                      <CircleAlert className="w-3 h-3 text-amber-400" />
                      待备 +{d.pending_files}
                    </span>
                  )}
                </div>
                <div className="flex items-center justify-between gap-2 text-[10px] font-mono-num text-slate-400">
                  <span className="whitespace-nowrap">
                    {d.backed_up_files.toLocaleString()}/{d.total_files.toLocaleString()} 文件
                  </span>
                  <span className="whitespace-nowrap">
                    {d.synced ? formatBytesHuman(d.total_bytes) : `待传 ${formatBytesHuman(d.pending_bytes)}`}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}

        {backupStatus?.last_error && (
          <Alert tone="error" compact>
            最近一次备份错误：{backupStatus.last_error}
          </Alert>
        )}

        <div className="text-[11px] text-slate-500">
          采用 SQLite WAL 一致性热快照 + Parquet 不可变分区增量同步（自动排除 <code className="text-slate-400">.env</code> 密钥与锁文件）；定时由 macOS{" "}
          <code className="text-slate-400">launchd</code> 纯脚本守护（0 AI 消耗），与 CLI <code className="text-slate-400">cairn backup</code> 及飞书{" "}
          <code className="text-slate-400">/backup</code> 三端共享。
        </div>
      </div>

      {/* Interactive K-line Explorer for Selected Cached Series */}
      {selected && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-slate-100">本地历史 K 线快速浏览</span>
              <span className={`px-2 py-0.5 rounded border text-[11px] ${marketBadgeStyle(selected.market)}`}>
                {selected.name ? (
                  <>
                    <span className="font-sans font-medium">{selected.name}</span>
                    <span className="ml-1 font-mono-num opacity-80">· {selected.symbol}</span>
                  </>
                ) : (
                  <span className="font-mono-num">{selected.symbol} · {selected.market}</span>
                )}
              </span>
              {loadingBars && <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />}
            </div>
            <div className="flex items-center gap-2">
              <div className="inline-flex rounded-lg bg-slate-900 p-0.5 border border-slate-800 text-xs">
                <button
                  type="button"
                  onClick={() => setAdjust("forward")}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
                    adjust === "forward" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  动态前复权
                </button>
                <button
                  type="button"
                  onClick={() => setAdjust("none")}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
                    adjust === "none" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  原始不复权
                </button>
              </div>
              {onJumpResearch && (
                <button
                  type="button"
                  onClick={() =>
                    onJumpResearch({ symbol: selected.symbol, period: selected.period })
                  }
                  className="inline-flex items-center gap-1 rounded-lg bg-slate-800/80 border border-slate-700/80 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700/80 transition cursor-pointer"
                >
                  去历史研究叠加指标
                  <ArrowUpRight className="w-3.5 h-3.5" />
                </button>
              )}
              <button
                type="button"
                onClick={() =>
                  onJumpBacktest({ symbol: selected.symbol, period: selected.period })
                }
                className="inline-flex items-center gap-1 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3 py-1.5 text-xs font-medium text-cyan-300 hover:bg-cyan-500/25 transition cursor-pointer"
              >
                用该标的回测
                <ArrowUpRight className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <KlineChart
            symbol={selected.symbol}
            symbolName={selected.name || symbolNames?.[selected.symbol.toUpperCase()]}
            period={selected.period}
            timezone={barsResp?.timezone}
            bars={barsResp?.bars ?? EMPTY_BARS}
            height={400}
          />
        </div>
      )}

      {/* Cached Series Table + Monthly Quota Ledger */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5">
        <div className="xl:col-span-8 rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <h3 className="text-sm font-semibold text-slate-100">Parquet 水位线索引 (`sync_coverage`)</h3>
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="筛选标的 / 名称 / 市场..."
                className="rounded-lg border border-slate-700/80 bg-slate-950/70 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-cyan-500 focus:outline-none w-56"
              />
            </div>
          </div>
          <div className="overflow-x-auto max-h-[380px]">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">周期 / 时段</th>
                  <th className="px-4 py-2.5 text-right">K 线数</th>
                  <th className="px-4 py-2.5">覆盖区间 (UTC)</th>
                  <th className="px-4 py-2.5">历史下限</th>
                  <th className="px-4 py-2.5 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {filteredItems.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="px-4 py-8 text-center text-slate-500 font-sans">
                      暂无本地缓存，请直接点击上方「一键同步」拉取观察池历史 K 线
                    </td>
                  </tr>
                ) : (
                  filteredItems.map((item) => {
                    const isSel =
                      selected?.symbol === item.symbol &&
                      selected?.period === item.period &&
                      selected?.session === item.session;
                    return (
                      <tr
                        key={`${item.symbol}-${item.period}-${item.session}`}
                        onClick={() => {
                          if (!isSel) setSelected(item);
                        }}
                        className={`cursor-pointer transition ${
                          isSel ? "bg-cyan-500/12" : "hover:bg-slate-800/45"
                        }`}
                      >
                        <td className="px-4 py-2.5">
                          <div className="flex items-center gap-2">
                            <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(item.market)}`}>
                              {item.market}
                            </span>
                            <div>
                              {item.name ? (
                                <>
                                  <div className="font-semibold text-slate-100 font-sans">{item.name}</div>
                                  <div className="text-[11px] text-slate-500 font-mono-num">{item.symbol}</div>
                                </>
                              ) : (
                                <div className="font-semibold text-slate-100">{item.symbol}</div>
                              )}
                            </div>
                          </div>
                        </td>
                        <td className="px-4 py-2.5 text-slate-300">
                          {item.period} · <span className="text-slate-500">{item.session}</span>
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-100 font-medium">
                          {item.bar_count.toLocaleString()}
                        </td>
                        <td className="px-4 py-2.5 text-[11px] text-slate-400">
                          {formatIsoShort(item.earliest_ts)} → {formatIsoShort(item.latest_ts)}
                        </td>
                        <td className="px-4 py-2.5 text-slate-400">{item.history_floor_date ?? "—"}</td>
                        <td className="px-4 py-2.5 text-right font-sans space-x-2.5 whitespace-nowrap">
                          {onJumpResearch && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                onJumpResearch({ symbol: item.symbol, period: item.period });
                              }}
                              className="text-slate-300 hover:text-cyan-200 font-medium cursor-pointer"
                            >
                              研究
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              onJumpBacktest({ symbol: item.symbol, period: item.period });
                            }}
                            className="text-cyan-400 hover:text-cyan-300 font-medium cursor-pointer"
                          >
                            回测 →
                          </button>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Monthly Quota Ledger */}
        <div className="xl:col-span-4 rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <h3 className="text-sm font-semibold text-slate-100">月度配额账本 (`monthly_symbol_quota`)</h3>
            <p className="text-[11px] text-slate-500 mt-0.5">
              已登记标的当月重复拉取零额外配额消耗
            </p>
          </div>
          <div className="overflow-x-auto max-h-[380px]">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">最近查询</th>
                  <th className="px-4 py-2.5 text-right">次数</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {(quotaData?.symbols ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={3} className="px-4 py-8 text-center text-slate-500 font-sans">
                      本月尚未产生外部历史 K 线查询记录
                    </td>
                  </tr>
                ) : (
                  quotaData!.symbols.map((row) => {
                    const symName = symbolNames?.[row.symbol.toUpperCase()];
                    return (
                      <tr key={row.symbol} className="hover:bg-slate-800/40">
                        <td className="px-4 py-2">
                          {symName ? (
                            <>
                              <div className="text-cyan-300 font-medium font-sans">{symName}</div>
                              <div className="text-[11px] text-slate-500 font-mono-num">{row.symbol}</div>
                            </>
                          ) : (
                            <div className="text-cyan-300 font-medium">{row.symbol}</div>
                          )}
                        </td>
                        <td className="px-4 py-2 text-slate-400 text-[11px]">
                          {formatIsoShort(row.last_seen_at)}
                        </td>
                        <td className="px-4 py-2 text-right text-slate-200">{row.query_count}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
