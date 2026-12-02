import { useCallback, useEffect, useMemo, useState } from "react";
import * as echarts from "echarts";
import { Layers, Loader2, RefreshCw } from "lucide-react";
import { usePersistedState } from "../../hooks/usePersistedState";
import { api, formatSignedPct } from "../../lib/api";
import { subtractCalendarYears } from "../../lib/date";
import type { Csi300EtfRatioResponse } from "../../types/api";
import { Alert } from "../ui/Alert";
import { EChartBox } from "./EChartBox";

type RangeKey = "1Y" | "3Y" | "5Y" | "10Y" | "ALL";

const CSI300_RANGE_STORAGE_KEY = "cairn.macro.csi300_range.v1";
const VALID_CSI300_RANGES = new Set<RangeKey>(["1Y", "3Y", "5Y", "10Y", "ALL"]);

function sanitizeCsi300Range(raw: unknown): RangeKey | undefined {
  return typeof raw === "string" && VALID_CSI300_RANGES.has(raw as RangeKey)
    ? (raw as RangeKey)
    : undefined;
}

const ETF_COLORS: Record<string, string> = {
  "510300.SH": "#38bdf8",
  "510310.SH": "#34d399",
  "510330.SH": "#a78bfa",
  "159919.SZ": "#f59e0b",
};

function computeStartDate(range: RangeKey, latestIso?: string | null): string | undefined {
  if (range === "ALL") return undefined;
  const years = range === "1Y" ? 1 : range === "3Y" ? 3 : range === "5Y" ? 5 : 10;
  return subtractCalendarYears(latestIso, years);
}

export function Csi300EtfRatioChart() {
  const [data, setData] = useState<Csi300EtfRatioResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshNotice, setRefreshNotice] = useState<string | null>(null);
  const [range, setRange] = usePersistedState<RangeKey>(
    CSI300_RANGE_STORAGE_KEY,
    "5Y",
    sanitizeCsi300Range
  );

  const loadData = useCallback(async (forceUpstream = false) => {
    setLoading(true);
    setRefreshing(forceUpstream);
    setError(null);
    if (forceUpstream) {
      setRefreshNotice(null);
    }
    try {
      const res = await api.getCsi300EtfRatio(forceUpstream ? { refresh: true } : undefined);
      setData(res);
      if (forceUpstream && res.refresh_result) {
        const errs = Object.entries(res.refresh_result.errors ?? {});
        if (errs.length > 0) {
          setRefreshNotice(
            `已同步最新数据（更新 ${res.refresh_result.updated_tables ?? 0} 张表），但有 ${errs.length} 项源告警：${errs[0][0]} (${errs[0][1].slice(0, 80)})`
          );
        } else {
          setRefreshNotice(
            `已拉取上游最新数据（更新 ${res.refresh_result.updated_tables ?? 0} 张表，截至 ${res.summary?.latest_date ?? "—"}）`
          );
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadData(false);
  }, [loadData]);

  const filteredSeries = useMemo(() => {
    if (!data?.series?.length) return [];
    const cutoff = computeStartDate(range, data.summary?.latest_date);
    if (!cutoff) return data.series;
    return data.series.filter((p) => p.date >= cutoff);
  }, [data, range]);

  const option = useMemo<echarts.EChartsOption>(() => {
    const dates = filteredSeries.map((p) => p.date);
    const ratios = filteredSeries.map((p) => p.ratio_pct);
    const idxClose = filteredSeries.map((p) => p.csi300_close);
    const etfs = data?.etfs ?? [];

    const stackedSeries: echarts.SeriesOption[] = etfs.map((meta) => {
      const color = ETF_COLORS[meta.ts_code] ?? "#94a3b8";
      return {
        name: `${meta.short_name} (${meta.ts_code.slice(0, 6)})`,
        type: "line",
        stack: "etf_mv",
        xAxisIndex: 1,
        yAxisIndex: 2,
        showSymbol: false,
        smooth: false,
        lineStyle: { width: 1, color },
        itemStyle: { color },
        areaStyle: { opacity: 0.42 },
        data: filteredSeries.map((p) => p.breakdown[meta.ts_code] ?? 0),
      };
    });

    return {
      backgroundColor: "transparent",
      animationDuration: 300,
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross", lineStyle: { color: "rgba(56,189,248,0.4)" } },
        backgroundColor: "rgba(15, 23, 42, 0.96)",
        borderColor: "rgba(148, 163, 184, 0.25)",
        textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
        formatter: (params: unknown) => {
          const list = Array.isArray(params) ? params : [];
          if (!list.length) return "";
          const idx = (list[0] as { dataIndex?: number }).dataIndex ?? 0;
          const pt = filteredSeries[idx];
          if (!pt) return "";
          const rows = [
            `<div style="font-weight:600;margin-bottom:4px;color:#f8fafc">${pt.date}</div>`,
            `<div style="color:#38bdf8">占沪深300流通市值: <strong>${pt.ratio_pct.toFixed(3)}%</strong></div>`,
            pt.total_mv_ratio_pct != null
              ? `<div style="color:#94a3b8">占沪深300总市值: ${pt.total_mv_ratio_pct.toFixed(3)}%</div>`
              : "",
            `<div style="color:#34d399">头部4只ETF合计: <strong>${pt.etf_total_mv_yi.toLocaleString()} 亿元</strong></div>`,
            `<div style="color:#cbd5e1">沪深300流通市值: ${(pt.csi300_float_mv_yi / 10000).toFixed(2)} 万亿元</div>`,
            pt.csi300_close != null
              ? `<div style="color:#fbbf24">沪深300点位: ${pt.csi300_close.toFixed(2)}${pt.csi300_pe_ttm != null ? ` · PE(TTM) ${pt.csi300_pe_ttm.toFixed(1)}` : ""}</div>`
              : "",
            `<div style="margin-top:4px;padding-top:4px;border-top:1px solid rgba(148,163,184,0.2);font-size:11px;color:#94a3b8">`,
            ...etfs.map((m) => {
              const v = pt.breakdown[m.ts_code] ?? 0;
              return `<div>${m.short_name}(${m.ts_code.slice(0, 6)}): <span style="color:#e2e8f0">${v.toFixed(1)} 亿</span></div>`;
            }),
            `</div>`,
          ];
          return rows.filter(Boolean).join("");
        },
      },
      axisPointer: {
        link: [{ xAxisIndex: "all" }],
      },
      legend: {
        top: 2,
        left: 8,
        textStyle: { color: "#94a3b8", fontSize: 11 },
        itemWidth: 12,
        itemHeight: 8,
      },
      grid: [
        { left: 62, right: 64, top: 44, height: "48%" },
        { left: 62, right: 64, top: "64%", height: "23%" },
      ],
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: [0, 1],
          start: 0,
          end: 100,
        },
        {
          type: "slider",
          xAxisIndex: [0, 1],
          bottom: 6,
          height: 18,
          borderColor: "rgba(148,163,184,0.2)",
          backgroundColor: "rgba(15,23,42,0.7)",
          fillerColor: "rgba(56,189,248,0.18)",
          textStyle: { color: "#94a3b8", fontSize: 10 },
        },
      ],
      xAxis: [
        {
          type: "category",
          data: dates,
          boundaryGap: false,
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
          axisLabel: { show: false },
          axisTick: { show: false },
        },
        {
          type: "category",
          gridIndex: 1,
          data: dates,
          boundaryGap: false,
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
          axisLabel: { color: "#64748b", fontSize: 10, hideOverlap: true },
        },
      ],
      yAxis: [
        {
          type: "value",
          name: "占比 (%)",
          nameTextStyle: { color: "#38bdf8", fontSize: 10 },
          scale: true,
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: {
            color: "#38bdf8",
            fontSize: 10,
            formatter: (v: number) => `${v.toFixed(2)}%`,
          },
        },
        {
          type: "value",
          name: "沪深300点位",
          nameTextStyle: { color: "#fbbf24", fontSize: 10 },
          scale: true,
          splitLine: { show: false },
          axisLabel: {
            color: "#fbbf24",
            fontSize: 10,
            formatter: (v: number) => `${v.toFixed(0)}`,
          },
        },
        {
          type: "value",
          gridIndex: 1,
          name: "ETF规模(亿)",
          nameTextStyle: { color: "#94a3b8", fontSize: 10 },
          splitNumber: 3,
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: {
            color: "#94a3b8",
            fontSize: 10,
            formatter: (v: number) => `${v.toFixed(0)}`,
          },
        },
      ],
      series: [
        {
          name: "头部300ETF占流通市值 (%)",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 0,
          data: ratios,
          showSymbol: false,
          lineStyle: { color: "#38bdf8", width: 2 },
          itemStyle: { color: "#38bdf8" },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: "rgba(56, 189, 248, 0.30)" },
              { offset: 1, color: "rgba(56, 189, 248, 0.02)" },
            ]),
          },
        },
        {
          name: "沪深300收盘点位",
          type: "line",
          xAxisIndex: 0,
          yAxisIndex: 1,
          data: idxClose,
          showSymbol: false,
          lineStyle: { color: "#fbbf24", width: 1.4, type: "dashed" },
          itemStyle: { color: "#fbbf24" },
        },
        ...stackedSeries,
      ],
    };
  }, [filteredSeries, data]);

  const summary = data?.summary ?? null;

  return (
    <div className="space-y-4">
      {/* Header & Controls */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">
            <Layers className="w-4 h-4" />
          </span>
          <div>
            <h2 className="text-sm font-semibold text-slate-100">
              头部沪深300 ETF 市值占沪深300流通市值比例
            </h2>
            <p className="text-[11px] text-slate-500">
              口径：华泰柏瑞(510300) + 易方达(510310) + 华夏(510330) + 嘉实(159919) 日频总市值 ÷ 沪深300(000300.SH)当日流通市值
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-lg bg-slate-900/90 p-0.5 border border-slate-800 text-[11px]">
            {(["1Y", "3Y", "5Y", "10Y", "ALL"] as RangeKey[]).map((k) => (
              <button
                key={k}
                type="button"
                onClick={() => setRange(k)}
                className={`px-2.5 py-1 rounded-md font-mono-num font-medium transition cursor-pointer ${
                  range === k ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                }`}
              >
                {k === "ALL" ? "全部" : k}
              </button>
            ))}
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void loadData(true)}
            title="从上游增量拉取最新沪深300流通市值、四大ETF份额与净值并重算"
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900/80 px-2.5 py-1.5 text-xs text-slate-300 hover:text-cyan-300 disabled:opacity-50 transition cursor-pointer"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin text-cyan-400" : ""}`} />
            {refreshing ? "同步中..." : "刷新"}
          </button>
        </div>
      </div>

      {error && (
        <Alert tone="error" compact dismissible onDismiss={() => setError(null)}>
          {error}
        </Alert>
      )}
      {refreshNotice && (
        <Alert
          tone={refreshNotice.includes("告警") ? "warning" : "info"}
          compact
          dismissible
          onDismiss={() => setRefreshNotice(null)}
        >
          {refreshNotice}
        </Alert>
      )}

      {loading && !data ? (
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] py-20 flex flex-col items-center justify-center gap-2 text-xs text-slate-400">
          <Loader2 className="w-5 h-5 animate-spin text-cyan-400" />
          正在从本地 Parquet 宏观库加载沪深300 ETF 占比序列...
        </div>
      ) : !data?.ready || !summary ? (
        <div className="rounded-xl border border-dashed border-slate-800 bg-[#0d1424] p-10 text-center space-y-2">
          <p className="text-sm font-medium text-slate-300">
            {data?.message ?? "暂无沪深300 ETF 占比缓存数据"}
          </p>
          <p className="text-xs text-slate-500">
            后台 Tushare 归档同步完成后点击右上角「刷新」即可立即可视化。
          </p>
        </div>
      ) : (
        <>
          {/* KPI Strip */}
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 font-mono-num">
            <div className="rounded-xl border border-cyan-500/25 bg-[#0d1424] px-4 py-3">
              <div className="text-[11px] font-sans text-slate-400">最新占沪深300流通市值比例</div>
              <div className="text-xl font-bold text-cyan-300 mt-1">{summary.latest_ratio_pct.toFixed(3)}%</div>
              <div className="text-[11px] text-slate-500 mt-0.5 font-sans">
                历史分位 <strong className="text-slate-200 font-mono-num">{summary.percentile_pct.toFixed(1)}%</strong>
                {summary.delta_20d_pct != null && (
                  <>
                    {" · "}近20日{" "}
                    <strong className={`font-mono-num ${summary.delta_20d_pct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                      {formatSignedPct(summary.delta_20d_pct, 3)}
                    </strong>
                  </>
                )}
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] px-4 py-3">
              <div className="text-[11px] font-sans text-slate-400">头部 4 只 300ETF 合并规模</div>
              <div className="text-xl font-bold text-emerald-300 mt-1">
                {summary.latest_etf_total_mv_yi.toLocaleString(undefined, { maximumFractionDigits: 1 })}
                <span className="text-xs font-normal text-slate-400 ml-1 font-sans">亿元</span>
              </div>
              <div className="text-[11px] text-slate-500 mt-0.5">
                截至 {summary.latest_date} · 共 {summary.points_count.toLocaleString()} 个交易日
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] px-4 py-3">
              <div className="text-[11px] font-sans text-slate-400">沪深300 流通市值 / 点位</div>
              <div className="text-xl font-bold text-slate-100 mt-1">
                {(summary.latest_csi300_float_mv_yi / 10000).toFixed(2)}
                <span className="text-xs font-normal text-slate-400 ml-1 font-sans">万亿元</span>
              </div>
              <div className="text-[11px] text-slate-500 mt-0.5">
                {summary.latest_csi300_close != null ? `点位 ${summary.latest_csi300_close.toFixed(2)}` : "—"}
                {summary.latest_csi300_pe_ttm != null ? ` · PE(TTM) ${summary.latest_csi300_pe_ttm.toFixed(2)}` : ""}
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] px-4 py-3">
              <div className="text-[11px] font-sans text-slate-400">全历史极值区间</div>
              <div className="text-sm font-bold text-slate-100 mt-1.5 space-y-0.5">
                <div className="text-emerald-300">
                  峰值 {summary.max_ratio_pct.toFixed(3)}%{" "}
                  <span className="text-[10px] font-normal text-slate-500">({summary.max_ratio_date})</span>
                </div>
                <div className="text-slate-400">
                  谷值 {summary.min_ratio_pct.toFixed(3)}%{" "}
                  <span className="text-[10px] font-normal text-slate-500">({summary.min_ratio_date})</span>
                </div>
              </div>
            </div>
          </div>

          {/* Per-ETF Latest Chips */}
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-2.5 font-mono-num text-xs">
            {data.etfs.map((m) => (
              <div
                key={m.ts_code}
                className="rounded-lg border border-slate-800/80 bg-slate-900/55 px-3 py-2 flex items-center justify-between gap-2"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <span
                      className="inline-block w-2 h-2 rounded-full shrink-0"
                      style={{ backgroundColor: ETF_COLORS[m.ts_code] ?? "#94a3b8" }}
                    />
                    <span className="font-sans font-semibold text-slate-200 truncate">{m.short_name}</span>
                  </div>
                  <div className="text-[10px] text-slate-500 mt-0.5">
                    {m.ts_code} · 份额截至 {m.latest_share_date ?? m.latest_date ?? "—"}
                  </div>
                </div>
                <div className="text-right shrink-0">
                  <div className="font-semibold text-slate-100">
                    {m.latest_mv_yi != null ? `${m.latest_mv_yi.toFixed(1)} 亿` : "—"}
                  </div>
                  <div className="text-[10px] text-slate-500">
                    {m.latest_share_yi != null ? `${m.latest_share_yi.toFixed(1)} 亿份` : ""}
                  </div>
                </div>
              </div>
            ))}
          </div>

          {/* Main Dual-Pane ECharts Visualization */}
          <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
            <div className="flex items-center justify-between mb-2">
              <div className="text-xs font-semibold text-slate-200">
                占比走势 vs 沪深300点位（上图）· 四大龙头 300ETF 规模堆叠（下图）
              </div>
              <span className="text-[11px] text-slate-500 font-mono-num">
                {filteredSeries[0]?.date ?? "—"} ~ {filteredSeries[filteredSeries.length - 1]?.date ?? "—"} ({filteredSeries.length} 交易日)
              </span>
            </div>
            <EChartBox option={option} height={500} />
          </div>
        </>
      )}
    </div>
  );
}
