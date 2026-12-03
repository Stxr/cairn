import { useCallback, useEffect, useId, useMemo, useState } from "react";
import { useInterval } from "ahooks";
import {
  Activity,
  AlertTriangle,
  BellRing,
  CheckCircle2,
  Clock,
  CloudUpload,
  DatabaseZap,
  Flame,
  Loader2,
  Play,
  RefreshCw,
  Server,
  ShieldCheck,
  Wrench,
  XCircle,
} from "lucide-react";
import { Alert } from "../components/ui/Alert";
import { KpiCard } from "../components/ui/KpiCard";
import { Select, type SelectOption } from "../components/ui/Select";
import { toast } from "../components/ui/Toast";
import { usePersistedRecord } from "../hooks/usePersistedState";
import { api, formatIsoShort, marketBadgeStyle } from "../lib/api";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  OpsErrorLogItem,
  OpsGapsResponse,
  OpsJobRunItem,
  OpsReportResponse,
} from "../types/api";

interface OpsCenterViewProps {
  active: boolean;
  onDataChanged: () => void;
}

const HOURS_OPTIONS: SelectOption<string>[] = [
  { value: "24", label: "最近 24 小时" },
  { value: "72", label: "最近 72 小时" },
  { value: "168", label: "最近 7 天" },
];

const LOOKBACK_OPTIONS: SelectOption<string>[] = [
  { value: "7", label: "近 7 天" },
  { value: "14", label: "近 14 天" },
  { value: "30", label: "近 30 天" },
];

const MARKET_FILTER_OPTIONS: SelectOption<string>[] = [
  { value: "ALL", label: "全部市场 (CN/HK/US)" },
  { value: "CN", label: "仅 A 股 (CN)" },
  { value: "HK", label: "仅港股 (HK)" },
  { value: "US", label: "仅美股 (US)" },
];

function jobStatusBadge(status: string): { label: string; cls: string } {
  if (status === "ok") {
    return {
      label: "正常完成",
      cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    };
  }
  if (status === "running") {
    return {
      label: "运行中",
      cls: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
    };
  }
  if (status === "partial_failed") {
    return {
      label: "部分失败",
      cls: "bg-amber-500/15 text-amber-300 border-amber-500/30",
    };
  }
  return {
    label: status || "失败",
    cls: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  };
}

function scheduleJobKey(name: string): string {
  if (name === "daily-sync-apac") return "daily_sync:cn,hk";
  if (name === "daily-sync-us") return "daily_sync:us";
  if (name === "daily-gap-check") return "daily_gap_check";
  if (name === "catalog-sync") return "catalog_sync";
  return name;
}

const OPS_PREFS_STORAGE_KEY = "cairn.ops.prefs.v1";

interface OpsViewPrefs {
  windowHours: string;
  lookbackDays: string;
  gapMarket: string;
}

const DEFAULT_OPS_PREFS: OpsViewPrefs = {
  windowHours: "24",
  lookbackDays: "14",
  gapMarket: "ALL",
};

const VALID_HOURS = new Set<string>(HOURS_OPTIONS.map((o) => o.value));
const VALID_LOOKBACKS = new Set<string>(LOOKBACK_OPTIONS.map((o) => o.value));
const VALID_MARKETS = new Set<string>(MARKET_FILTER_OPTIONS.map((o) => o.value));

function sanitizeOpsPrefs(raw: unknown): Partial<OpsViewPrefs> {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: Partial<OpsViewPrefs> = {};
  if (typeof obj.windowHours === "string" && VALID_HOURS.has(obj.windowHours)) {
    out.windowHours = obj.windowHours;
  }
  if (typeof obj.lookbackDays === "string" && VALID_LOOKBACKS.has(obj.lookbackDays)) {
    out.lookbackDays = obj.lookbackDays;
  }
  if (typeof obj.gapMarket === "string" && VALID_MARKETS.has(obj.gapMarket)) {
    out.gapMarket = obj.gapMarket;
  }
  return out;
}

export function OpsCenterView({ active, onDataChanged }: OpsCenterViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("ops"), []);

  const { prefs: opsPrefs, setPref: setOpsPref, updatePrefs: updateOpsPrefs } =
    usePersistedRecord<OpsViewPrefs>(
      OPS_PREFS_STORAGE_KEY,
      DEFAULT_OPS_PREFS,
      sanitizeOpsPrefs
    );
  const { windowHours, lookbackDays, gapMarket } = opsPrefs;
  const setWindowHours = (v: string) => setOpsPref("windowHours", v);
  const setLookbackDays = (v: string) => setOpsPref("lookbackDays", v);
  const setGapMarket = (v: string) => setOpsPref("gapMarket", v);
  const [sourceFilter, setSourceFilter] = useState<string>(
    () => initialQuery.get("source")?.trim() || "ALL"
  );

  useEffect(() => {
    const patch: Partial<OpsViewPrefs> = {};
    if (initialQuery.has("hours")) {
      patch.windowHours = readEnumParam(initialQuery, "hours", ["24", "72", "168"] as const, "24");
    }
    if (initialQuery.has("lookback")) {
      patch.lookbackDays = readEnumParam(initialQuery, "lookback", ["7", "14", "30"] as const, "14");
    }
    if (initialQuery.has("market")) {
      patch.gapMarket = readEnumParam(initialQuery, "market", ["ALL", "CN", "HK", "US"] as const, "ALL");
    }
    if (Object.keys(patch).length > 0) updateOpsPrefs(patch);
  }, [initialQuery, updateOpsPrefs]);

  useTabQuerySync(
    "ops",
    active,
    {
      hours: windowHours !== "24" ? windowHours : undefined,
      lookback: lookbackDays !== "14" ? lookbackDays : undefined,
      market: gapMarket !== "ALL" ? gapMarket : undefined,
      source: sourceFilter !== "ALL" ? sourceFilter : undefined,
    },
    (params) => {
      const patch: Partial<OpsViewPrefs> = {};
      if (params.has("hours")) {
        patch.windowHours = readEnumParam(params, "hours", ["24", "72", "168"] as const, "24");
      }
      if (params.has("lookback")) {
        patch.lookbackDays = readEnumParam(params, "lookback", ["7", "14", "30"] as const, "14");
      }
      if (params.has("market")) {
        patch.gapMarket = readEnumParam(params, "market", ["ALL", "CN", "HK", "US"] as const, "ALL");
      }
      if (Object.keys(patch).length > 0) updateOpsPrefs(patch);
      setSourceFilter(params.get("source")?.trim() || "ALL");
    }
  );

  const [report, setReport] = useState<OpsReportResponse | null>(null);
  const [gapsData, setGapsData] = useState<OpsGapsResponse | null>(null);
  const [filteredErrors, setFilteredErrors] = useState<OpsErrorLogItem[]>([]);

  const [loadingReport, setLoadingReport] = useState(false);
  const [loadingGaps, setLoadingGaps] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const schedCaptionId = useId();
  const gapsCaptionId = useId();
  const hotspotsCaptionId = useId();
  const errorsCaptionId = useId();

  const loadReport = useCallback(
    async (silent = false) => {
      if (!silent) setLoadingReport(true);
      try {
        const hrs = Number(windowHours) || 24;
        const [rep, errs] = await Promise.all([
          api.getOpsReport(hrs),
          api.getOpsErrors({
            source: sourceFilter === "ALL" ? undefined : sourceFilter,
            limit: 80,
          }),
        ]);
        setReport(rep);
        setFilteredErrors(errs.items);
        setLoadError(null);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "加载运维报告失败";
        setLoadError(msg);
        if (!silent) toast.error(msg);
      } finally {
        if (!silent) setLoadingReport(false);
      }
    },
    [windowHours, sourceFilter]
  );

  const loadGaps = useCallback(
    async (silent = false) => {
      if (!silent) setLoadingGaps(true);
      try {
        const res = await api.getOpsGaps({
          lookbackDays: Number(lookbackDays) || 14,
          market: gapMarket,
        });
        setGapsData(res);
      } catch (err) {
        if (!silent) {
          toast.error(err instanceof Error ? err.message : "巡检 1m 分钟线缺口失败");
        }
      } finally {
        if (!silent) setLoadingGaps(false);
      }
    },
    [lookbackDays, gapMarket]
  );

  useEffect(() => {
    void loadReport();
  }, [loadReport]);

  useEffect(() => {
    void loadGaps();
  }, [loadGaps]);

  const anyBgRunning = Boolean(
    report?.active_tasks?.repair_gaps ||
      report?.active_tasks?.sync_daily ||
      report?.backup?.running
  );

  // Light polling only while a background task is active and this tab is visible
  useInterval(
    () => {
      void loadReport(true);
      void loadGaps(true);
    },
    active && anyBgRunning ? 4500 : undefined
  );

  const latestJobMap = useMemo(() => {
    const map: Record<string, OpsJobRunItem> = {};
    for (const run of report?.latest_by_job ?? []) {
      map[run.job_name] = run;
    }
    return map;
  }, [report]);

  const sourceOptions = useMemo<SelectOption<string>[]>(() => {
    const base: SelectOption<string>[] = [{ value: "ALL", label: "全部错误来源" }];
    const seen = new Set<string>();
    for (const s of report?.summary.by_source ?? []) {
      if (s.source && !seen.has(s.source)) {
        seen.add(s.source);
        base.push({ value: s.source, label: `${s.source} (${s.count})` });
      }
    }
    return base;
  }, [report]);

  const handleRefreshAll = async () => {
    await Promise.all([loadReport(), loadGaps()]);
    toast.success("已刷新运维监控、定时任务与缺口巡检状态", { id: "cairn-ops-refresh" });
  };

  const handleRepairGaps = async () => {
    setBusyAction("repair");
    try {
      const res = await api.repairOpsGaps({
        lookback_days: Number(lookbackDays) || 14,
        market: gapMarket === "ALL" ? null : gapMarket,
        max_retries: 15,
        background: true,
      });
      toast.success(res.message || "已启动后台精确补洞");
      await loadReport(true);
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "启动补洞失败");
    } finally {
      setBusyAction(null);
    }
  };

  const handleTriggerDailySync = async (markets: string[] | null, label: string) => {
    setBusyAction(`sync:${label}`);
    try {
      const res = await api.runOpsDailySync({
        markets,
        max_retries: 15,
        background: true,
      });
      toast.success(res.message || `已启动后台增量同步 (${label})`);
      await loadReport(true);
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "触发每日同步失败");
    } finally {
      setBusyAction(null);
    }
  };

  const handleAlertTest = async () => {
    setBusyAction("alert");
    try {
      const res = await api.sendOpsAlertTest();
      const channels = Object.entries(res.outcomes)
        .map(([k, v]) => `${k}:${v ? "OK" : "FAIL"}`)
        .join(" · ");
      if (res.ok) {
        toast.success("测试运维告警已发送", { description: channels || "已投递" });
      } else {
        toast.warning("未命中可用告警通道", {
          description: channels || "请检查 ~/.cairn/.env 中的飞书与通知配置",
        });
      }
      await loadReport(true);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "发送测试告警失败");
    } finally {
      setBusyAction(null);
    }
  };

  const handleScheduleToggle = async (enabled: boolean) => {
    setBusyAction("schedule");
    try {
      const res = await api.updateOpsSchedule({ enabled });
      toast.success(
        res.enabled
          ? `已启用/刷新 ${res.installed_count ?? res.schedules.length} 项 macOS launchd 定时任务`
          : "已卸载数据同步 launchd 定时任务"
      );
      await loadReport(true);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "更新定时任务失败");
    } finally {
      setBusyAction(null);
    }
  };

  const daemonOnline = Boolean(report?.daemon.running || report?.daemon.launchd.loaded);
  const keepAliveOn = Boolean(report?.daemon.launchd.loaded);
  const allSchedulesLoaded =
    (report?.schedules.length ?? 0) > 0 &&
    (report?.schedules.every((s) => s.loaded) ?? false);

  return (
    <div className="space-y-5">
      {loadError && (
        <Alert
          tone="error"
          title="运维数据加载异常"
          dismissible
          onDismiss={() => setLoadError(null)}
        >
          {loadError}
        </Alert>
      )}

      {/* Action Toolbar */}
      <section className="rounded-xl border border-slate-800/90 bg-slate-900/50 p-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <div
            className={`h-10 w-10 rounded-xl border flex items-center justify-center shrink-0 ${
              daemonOnline
                ? "bg-emerald-500/12 border-emerald-500/30 text-emerald-300"
                : "bg-rose-500/12 border-rose-500/30 text-rose-300"
            }`}
          >
            <Server className="w-5 h-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-semibold text-slate-100">
                Cairn 常态化运维与自愈中枢
              </span>
              <span
                className={`px-2 py-0.5 rounded-md border text-[11px] font-medium ${
                  keepAliveOn
                    ? "bg-emerald-500/15 border-emerald-500/30 text-emerald-300"
                    : "bg-amber-500/15 border-amber-500/30 text-amber-300"
                }`}
              >
                {keepAliveOn
                  ? `launchd KeepAlive · PID ${report?.daemon.launchd.pid ?? "—"}`
                  : "KeepAlive 未启用"}
              </span>
              {anyBgRunning && (
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-cyan-500/35 bg-cyan-500/15 text-[11px] text-cyan-300">
                  <Loader2 className="w-3 h-3 animate-spin" />
                  后台运维任务运行中
                </span>
              )}
            </div>
            <p className="text-xs text-slate-400 mt-0.5 truncate">
              Longbridge 优先增量 · 15 次自动退避重试 · 失败落库{" "}
              <code className="text-slate-300">cairn_ops.sqlite</code> 并推送飞书告警
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void handleTriggerDailySync(null, "全三地")}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-cyan-500/35 bg-cyan-500/12 hover:bg-cyan-500/20 text-xs font-medium text-cyan-200 transition cursor-pointer disabled:opacity-50"
          >
            {busyAction === "sync:全三地" ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Play className="w-3.5 h-3.5" />
            )}
            立即增量同步
          </button>

          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void handleRepairGaps()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-amber-500/35 bg-amber-500/12 hover:bg-amber-500/20 text-xs font-medium text-amber-200 transition cursor-pointer disabled:opacity-50"
          >
            {busyAction === "repair" ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Wrench className="w-3.5 h-3.5" />
            )}
            立即精确补洞
          </button>

          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void handleAlertTest()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-800/80 hover:bg-slate-800 text-xs font-medium text-slate-200 transition cursor-pointer disabled:opacity-50"
          >
            {busyAction === "alert" ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <BellRing className="w-3.5 h-3.5 text-cyan-300" />
            )}
            测试飞书告警
          </button>

          <button
            type="button"
            disabled={loadingReport || loadingGaps}
            onClick={() => void handleRefreshAll()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-900 hover:bg-slate-800 text-xs font-medium text-slate-300 transition cursor-pointer disabled:opacity-50"
          >
            <RefreshCw
              className={`w-3.5 h-3.5 ${loadingReport || loadingGaps ? "animate-spin text-cyan-400" : ""}`}
            />
            刷新
          </button>
        </div>
      </section>

      {/* Top KPI Row */}
      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3">
        <KpiCard
          label="常驻守护 (Daemon)"
          value={daemonOnline ? "在线 RUNNING" : "已停止"}
          sublabel={
            keepAliveOn
              ? `${report?.daemon.launchd.label} · 防休眠保活`
              : "建议开启 macOS launchd KeepAlive"
          }
          tone={daemonOnline ? "positive" : "negative"}
        />
        <KpiCard
          label={`近 ${windowHours}h 故障错误`}
          value={report ? String(report.window_error_count) : "—"}
          sublabel={
            report
              ? `历史累计 ${report.summary.total} 条 · 热点 ${report.hotspots.length} 类`
              : "读取 cairn_ops.sqlite 中..."
          }
          tone={(report?.window_error_count ?? 0) === 0 ? "positive" : "negative"}
        />
        <KpiCard
          label={`近 ${lookbackDays} 天 1m 缺口`}
          value={gapsData ? `${gapsData.total_gaps} 处` : "扫描中..."}
          sublabel={
            gapsData
              ? `影响 ${gapsData.affected_symbols_count}/${gapsData.cached_symbols} 只 · 已核实无成交 ${report?.verified_gaps_count ?? 0}`
              : "零 API 扫描本地 Parquet"
          }
          tone={
            !gapsData
              ? "accent"
              : gapsData.total_gaps === 0
              ? "positive"
              : gapsData.missing_day_count > 0
              ? "negative"
              : "warning"
          }
        />
        <KpiCard
          label="Google Drive 云端备份"
          value={
            report?.backup.running
              ? "备份中..."
              : report?.backup.last_status === "ok"
              ? "已同步 OK"
              : report?.backup.last_status ?? "—"
          }
          sublabel={
            report?.backup.schedule.enabled
              ? `每 ${report.backup.schedule.interval_hours}h · ${formatIsoShort(report.backup.last_finished_at).replace(/^\d{4}\//, "")}`
              : "定时未开启"
          }
          tone={
            report?.backup.last_status === "ok"
              ? "positive"
              : report?.backup.last_status === "error"
              ? "negative"
              : "warning"
          }
        />
      </div>

      {/* Background Sync Corpus Banner (decoupled from LiveMonitor watchlist) */}
      {report?.sync_corpus && (
        <section className="rounded-xl border border-slate-800/90 bg-slate-900/45 px-4 py-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-start gap-2.5 min-w-0">
            <DatabaseZap className="w-4 h-4 text-cyan-400 mt-0.5 shrink-0" />
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2 text-xs font-medium text-slate-200">
                <span>后台自动同步池（与实时监控看板解耦）</span>
                <span className="px-2 py-0.5 rounded border border-cyan-500/30 bg-cyan-500/10 text-cyan-300 font-mono">
                  {report.sync_corpus.total_symbols} 只主池 (CN {report.sync_corpus.by_market.CN ?? 0} · HK{" "}
                  {report.sync_corpus.by_market.HK ?? 0} · US {report.sync_corpus.by_market.US ?? 0})
                </span>
                {report.sync_corpus.day_only_tushare_count > 0 && (
                  <span className="px-2 py-0.5 rounded border border-emerald-500/30 bg-emerald-500/10 text-emerald-300 font-mono">
                    +{report.sync_corpus.day_only_tushare_count} 只 Tushare 日线 ETF（零配额）
                  </span>
                )}
              </div>
              <p className="text-[11px] text-slate-400 mt-1">
                实时监控关注池仅保留 <strong className="text-slate-200">{report.sync_corpus.watchlist_count}</strong> 只核心标的；
                后台盘后同步与缺口自愈自动覆盖全量已缓存 1m 语料（{report.sync_corpus.cached_1m_count} 只）与启用策略标的（
                {report.sync_corpus.strategy_count} 只），精简监控看板不会中断底库更新。
              </p>
            </div>
          </div>
          <div className="text-[11px] text-slate-400 font-mono shrink-0">
            配额预算 {report.sync_corpus.total_symbols} / {report.sync_corpus.monthly_quota_budget}
          </div>
        </section>
      )}

      {/* Section 2: Scheduled launchd Jobs + Recent Runs */}
      <section className="rounded-xl border border-slate-800/90 bg-slate-900/50 p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 id={schedCaptionId} className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Clock className="w-4 h-4 text-cyan-400" />
              常态化 macOS launchd 定时任务全景
            </h2>
            <p className="text-xs text-slate-400 mt-0.5">
              覆盖亚太/美股盘后增量、每日 1m 缺口自愈、每周证券目录刷新与每 6 小时 Google Drive 增量热备
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={busyAction !== null}
              onClick={() => void handleScheduleToggle(true)}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 hover:bg-emerald-500/20 text-xs font-medium text-emerald-300 transition cursor-pointer disabled:opacity-50"
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              {allSchedulesLoaded ? "刷新/重装定时" : "一键安装全部定时"}
            </button>
          </div>
        </div>

        <div
          tabIndex={0}
          role="region"
          aria-labelledby={schedCaptionId}
          className="overflow-auto max-h-[360px] rounded-lg border border-slate-800/80 focus:outline-none focus:ring-1 focus:ring-cyan-500/50"
        >
          <table className="w-full text-left border-separate border-spacing-0 text-xs">
            <thead className="sticky top-0 z-10 bg-[#0d1424] text-slate-400">
              <tr>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800 whitespace-nowrap">
                  任务名称
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800 whitespace-nowrap">
                  launchd 状态
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800 whitespace-nowrap">
                  触发计划
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800 whitespace-nowrap">
                  最近一次执行
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800 whitespace-nowrap">
                  耗时 / 重试
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium border-b border-slate-800">
                  摘要
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60">
              {(report?.schedules ?? []).map((sch) => {
                const lastRun = latestJobMap[scheduleJobKey(sch.name)];
                const badge = lastRun ? jobStatusBadge(lastRun.status) : null;
                return (
                  <tr key={sch.label} className="hover:bg-slate-800/35">
                    <td className="px-3 py-2.5 font-medium text-slate-200 whitespace-nowrap">
                      <div>{sch.name}</div>
                      <div className="text-[10px] text-slate-500 font-mono">{sch.label}</div>
                    </td>
                    <td className="px-3 py-2.5 whitespace-nowrap">
                      {sch.loaded ? (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-emerald-500/30 bg-emerald-500/12 text-emerald-300 text-[11px]">
                          <CheckCircle2 className="w-3 h-3" />
                          已加载
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-amber-500/30 bg-amber-500/12 text-amber-300 text-[11px]">
                          <XCircle className="w-3 h-3" />
                          未启用
                        </span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-slate-300 whitespace-nowrap">{sch.schedule}</td>
                    <td className="px-3 py-2.5 whitespace-nowrap">
                      {lastRun && badge ? (
                        <div className="flex items-center gap-1.5">
                          <span className={`px-1.5 py-0.5 rounded border text-[10px] ${badge.cls}`}>
                            {badge.label}
                          </span>
                          <span className="text-slate-400 font-mono-num">
                            {formatIsoShort(lastRun.started_at)}
                          </span>
                        </div>
                      ) : (
                        <span className="text-slate-500">待首次定时触发</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-slate-300 font-mono-num whitespace-nowrap">
                      {lastRun
                        ? `${lastRun.duration_seconds ?? 0}s · 重试 ${lastRun.retries_total}`
                        : "—"}
                    </td>
                    <td className="px-3 py-2.5 text-slate-400">
                      <div className="max-w-[300px] xl:max-w-[380px] truncate" title={lastRun?.summary || sch.log_path}>
                        {lastRun?.summary || `日志: ${sch.log_path}`}
                      </div>
                    </td>
                  </tr>
                );
              })}

              {/* Google Drive Backup row */}
              {report?.backup && (
                <tr className="hover:bg-slate-800/35">
                  <td className="px-3 py-2.5 font-medium text-slate-200 whitespace-nowrap">
                    <div className="inline-flex items-center gap-1.5">
                      <CloudUpload className="w-3.5 h-3.5 text-cyan-400" />
                      gdrive-backup
                    </div>
                    <div className="text-[10px] text-slate-500 font-mono">
                      {report.backup.schedule.label}
                    </div>
                  </td>
                  <td className="px-3 py-2.5 whitespace-nowrap">
                    {report.backup.schedule.enabled ? (
                      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-emerald-500/30 bg-emerald-500/12 text-emerald-300 text-[11px]">
                        <CheckCircle2 className="w-3 h-3" />
                        已加载
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-amber-500/30 bg-amber-500/12 text-amber-300 text-[11px]">
                        未启用
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-2.5 text-slate-300 whitespace-nowrap">
                    每 {report.backup.schedule.interval_hours} 小时
                  </td>
                  <td className="px-3 py-2.5 whitespace-nowrap">
                    <span
                      className={`px-1.5 py-0.5 rounded border text-[10px] mr-1.5 ${
                        jobStatusBadge(report.backup.last_status).cls
                      }`}
                    >
                      {jobStatusBadge(report.backup.last_status).label}
                    </span>
                    <span className="text-slate-400 font-mono-num">
                      {formatIsoShort(report.backup.last_finished_at || report.backup.last_run_at)}
                    </span>
                  </td>
                  <td className="px-3 py-2.5 text-slate-300 font-mono-num whitespace-nowrap">
                    {report.backup.last_duration_seconds != null
                      ? `${report.backup.last_duration_seconds}s`
                      : "—"}
                  </td>
                  <td className="px-3 py-2.5 text-slate-400">
                    {(() => {
                      const backupSummary = report.backup.last_error
                        ? `错误: ${report.backup.last_error}`
                        : `目标 ${report.backup.remote} · 本地 ${report.backup.local_data_mb.toFixed(1)} MB`;
                      return (
                        <div className="max-w-[300px] xl:max-w-[380px] truncate" title={backupSummary}>
                          {backupSummary}
                        </div>
                      );
                    })()}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Section 3: 1m Gap Audit & Precision Repair */}
      <section className="rounded-xl border border-slate-800/90 bg-slate-900/50 p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 id={gapsCaptionId} className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <DatabaseZap className="w-4 h-4 text-amber-400" />
              1m 分钟线完整性巡检与精确补洞
            </h2>
            <p className="text-xs text-slate-400 mt-0.5">
              自动识别盘中少根、断电空洞与整日缺失（自动兼容美股/港股半日市与法定节假日）；源头无成交自动记入{" "}
              <code className="text-slate-300">verified_gaps</code>
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="w-28">
              <Select
                value={lookbackDays}
                options={LOOKBACK_OPTIONS}
                onChange={setLookbackDays}
              />
            </div>
            <div className="w-44">
              <Select
                value={gapMarket}
                options={MARKET_FILTER_OPTIONS}
                onChange={setGapMarket}
              />
            </div>
            <button
              type="button"
              disabled={busyAction !== null || (gapsData?.total_gaps ?? 0) === 0}
              onClick={() => void handleRepairGaps()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-amber-500/35 bg-amber-500/15 hover:bg-amber-500/25 text-xs font-medium text-amber-200 transition cursor-pointer disabled:opacity-45"
            >
              {busyAction === "repair" ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Wrench className="w-3.5 h-3.5" />
              )}
              补全当前缺口
            </button>
          </div>
        </div>

        {gapsData && gapsData.total_gaps === 0 ? (
          <div className="rounded-lg border border-emerald-500/25 bg-emerald-500/8 px-4 py-3 text-xs text-emerald-300 flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span>
              近 {gapsData.lookback_days} 天已扫描 {gapsData.cached_symbols} 只缓存标的，未发现未核实的 1m 分钟线缺口。
            </span>
          </div>
        ) : (
          <div
            tabIndex={0}
            role="region"
            aria-labelledby={gapsCaptionId}
            className="overflow-auto max-h-[340px] rounded-lg border border-slate-800/80 focus:outline-none focus:ring-1 focus:ring-cyan-500/50"
          >
            <table className="w-full text-left border-separate border-spacing-0 text-xs">
              <thead className="sticky top-0 z-10 bg-[#0d1424] text-slate-400">
                <tr>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800">标的</th>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800">市场</th>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800">交易日</th>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800">缺口类型</th>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800">缺失时段 (当地)</th>
                  <th scope="col" className="px-3 py-2 font-medium border-b border-slate-800 text-right">缺口分钟数</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {(gapsData?.gaps ?? []).map((g) => (
                  <tr key={g.gap_key} className="hover:bg-slate-800/35">
                    <td className="px-3 py-2 whitespace-nowrap">
                      {g.name ? (
                        <div>
                          <div
                            className="text-slate-100 font-medium font-sans truncate max-w-[180px]"
                            title={g.name}
                          >
                            {g.name}
                          </div>
                          <div className="font-mono text-[11px] text-cyan-300/85">{g.symbol}</div>
                        </div>
                      ) : (
                        <span className="font-mono font-medium text-cyan-300">{g.symbol}</span>
                      )}
                    </td>
                    <td className="px-3 py-2 whitespace-nowrap">
                      <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(g.market)}`}>
                        {g.market}
                      </span>
                    </td>
                    <td className="px-3 py-2 font-mono-num text-slate-300 whitespace-nowrap">
                      {g.trade_date}
                    </td>
                    <td className="px-3 py-2 whitespace-nowrap">
                      <span
                        className={`px-1.5 py-0.5 rounded border text-[10px] ${
                          g.kind === "missing_day"
                            ? "bg-rose-500/15 text-rose-300 border-rose-500/30"
                            : "bg-amber-500/15 text-amber-300 border-amber-500/30"
                        }`}
                      >
                        {g.kind === "missing_day" ? "整日缺失" : "盘中少根"}
                      </span>
                    </td>
                    <td className="px-3 py-2 font-mono-num text-slate-200 whitespace-nowrap">
                      {g.start_local} ~ {g.end_local}
                    </td>
                    <td className="px-3 py-2 font-mono-num text-right text-amber-300 font-semibold whitespace-nowrap">
                      {g.missing_minutes}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Section 4: Error Hotspots & Raw Error Logs from cairn_ops.sqlite */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-4">
        {/* Hotspots */}
        <section className="xl:col-span-5 rounded-xl border border-slate-800/90 bg-slate-900/50 p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div>
              <h2 id={hotspotsCaptionId} className="text-sm font-semibold text-slate-100 flex items-center gap-2">
                <Flame className="w-4 h-4 text-rose-400" />
                错误热点排行
              </h2>
              <p className="text-xs text-slate-400 mt-0.5">按频次降序，一眼区分高频故障与偶发抖动</p>
            </div>
            <div className="w-32">
              <Select value={windowHours} options={HOURS_OPTIONS} onChange={setWindowHours} />
            </div>
          </div>

          {(report?.hotspots.length ?? 0) === 0 ? (
            <div className="rounded-lg border border-emerald-500/25 bg-emerald-500/8 px-3.5 py-3 text-xs text-emerald-300 flex items-center gap-2">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              <span>近 {windowHours} 小时内无故障错误热点，系统健康。</span>
            </div>
          ) : (
            <div
              tabIndex={0}
              role="region"
              aria-labelledby={hotspotsCaptionId}
              className="overflow-auto max-h-[380px] rounded-lg border border-slate-800/80 focus:outline-none focus:ring-1 focus:ring-cyan-500/50"
            >
              <table className="w-full text-left border-separate border-spacing-0 text-xs">
                <thead className="sticky top-0 z-10 bg-[#0d1424] text-slate-400">
                  <tr>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800 text-right">次数</th>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800">来源 / 端点</th>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800">错误类型与示例</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {(report?.hotspots ?? []).map((h, i) => (
                    <tr key={`${h.source}-${h.endpoint}-${h.error_type}-${i}`} className="hover:bg-slate-800/35">
                      <td className="px-2.5 py-2 text-right font-mono-num whitespace-nowrap align-top">
                        <span
                          className={`px-1.5 py-0.5 rounded font-semibold ${
                            h.count >= 5
                              ? "bg-rose-500/20 text-rose-300"
                              : "bg-amber-500/15 text-amber-300"
                          }`}
                        >
                          {h.count}
                        </span>
                      </td>
                      <td className="px-2.5 py-2 align-top">
                        <div className="text-cyan-300 font-mono text-[11px]">{h.source}</div>
                        <div className="text-slate-300 font-mono text-[11px] break-all">{h.endpoint}</div>
                      </td>
                      <td className="px-2.5 py-2 align-top">
                        <div className="text-amber-300 font-medium">{h.error_type || "Error"}</div>
                        <div className="text-slate-400 text-[11px] line-clamp-2" title={h.sample_message}>
                          {h.sample_message}
                        </div>
                        <div className="text-[10px] text-slate-500 font-mono-num mt-0.5">
                          最近: {formatIsoShort(h.last_at)}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Raw Error Log Stream */}
        <section className="xl:col-span-7 rounded-xl border border-slate-800/90 bg-slate-900/50 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 id={errorsCaptionId} className="text-sm font-semibold text-slate-100 flex items-center gap-2">
                <Activity className="w-4 h-4 text-cyan-400" />
                cairn_ops.sqlite 故障日志明细
              </h2>
              <p className="text-xs text-slate-400 mt-0.5">
                独立 WAL 运维库（默认保留 30 天）· 含 15 次重试耗尽记录、备份异常、Web 5xx 与上游拉取失败
              </p>
            </div>
            <div className="w-48">
              <Select
                value={sourceFilter}
                options={sourceOptions}
                onChange={setSourceFilter}
                searchable
                searchPlaceholder="搜索错误来源..."
                ariaLabel="按错误来源筛选"
              />
            </div>
          </div>

          {filteredErrors.length === 0 ? (
            <div className="rounded-lg border border-slate-800 bg-slate-950/60 px-4 py-6 text-center text-xs text-slate-400 flex flex-col items-center gap-1.5">
              <AlertTriangle className="w-4 h-4 text-emerald-400" />
              <span>当前筛选条件下无故障日志记录。</span>
            </div>
          ) : (
            <div
              tabIndex={0}
              role="region"
              aria-labelledby={errorsCaptionId}
              className="overflow-auto max-h-[380px] rounded-lg border border-slate-800/80 focus:outline-none focus:ring-1 focus:ring-cyan-500/50"
            >
              <table className="w-full text-left border-separate border-spacing-0 text-xs">
                <thead className="sticky top-0 z-10 bg-[#0d1424] text-slate-400">
                  <tr>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800 whitespace-nowrap">时间</th>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800 whitespace-nowrap">来源</th>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800 whitespace-nowrap">端点 / 标的</th>
                    <th scope="col" className="px-2.5 py-2 font-medium border-b border-slate-800">错误详情</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {filteredErrors.map((e) => (
                    <tr key={e.id} className="hover:bg-slate-800/35">
                      <td className="px-2.5 py-2 font-mono-num text-slate-400 whitespace-nowrap align-top">
                        {formatIsoShort(e.created_at)}
                      </td>
                      <td className="px-2.5 py-2 font-mono text-cyan-300 whitespace-nowrap align-top">
                        {e.source}
                      </td>
                      <td className="px-2.5 py-2 font-mono text-slate-200 whitespace-nowrap align-top">
                        {e.endpoint}
                      </td>
                      <td className="px-2.5 py-2 align-top">
                        <div className="text-rose-300 font-medium">
                          {e.error_type || "Error"}
                          {e.status_code ? ` (HTTP ${e.status_code})` : ""}
                        </div>
                        <div className="text-slate-300 break-words">{e.message}</div>
                        {e.context && Object.keys(e.context).length > 0 && (
                          <details className="mt-1">
                            <summary className="text-[11px] text-slate-500 hover:text-slate-300 cursor-pointer select-none">
                              查看上下文
                            </summary>
                            <pre className="mt-1 p-2 rounded bg-slate-950/90 border border-slate-800 text-[10px] text-slate-300 overflow-x-auto">
                              {JSON.stringify(e.context, null, 2)}
                            </pre>
                          </details>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
