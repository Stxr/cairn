import { useEffect, useMemo, useRef } from "react";
import * as echarts from "echarts";
import { usePersistedState } from "../../hooks/usePersistedState";
import { subtractCalendarDays } from "../../lib/date";
import type { MacroHistoryResponse } from "../../types/api";

interface MacroHistoryChartProps {
  data: MacroHistoryResponse;
  height?: number;
}

type RangePreset = "1m" | "3m" | "6m" | "1y" | "3y";

const MACRO_RANGE_STORAGE_KEY = "cairn.global.macro_range.v1";

const RANGE_OPTIONS: { id: RangePreset; label: string; calendarDays: number | null }[] = [
  { id: "1m", label: "近 1 月", calendarDays: 31 },
  { id: "3m", label: "近 3 月", calendarDays: 92 },
  { id: "6m", label: "近半年", calendarDays: 183 },
  { id: "1y", label: "近 1 年", calendarDays: 366 },
  { id: "3y", label: "近 3 年", calendarDays: null },
];

const VALID_MACRO_RANGES = new Set<RangePreset>(RANGE_OPTIONS.map((o) => o.id));

function sanitizeMacroRange(raw: unknown): RangePreset | undefined {
  return typeof raw === "string" && VALID_MACRO_RANGES.has(raw as RangePreset)
    ? (raw as RangePreset)
    : undefined;
}

function formatUnitVal(val: number | null | undefined, unit: string): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  return unit === "%" ? `${val >= 0 ? "+" : ""}${val.toFixed(2)}%` : `${val.toFixed(1)}`;
}

export function MacroHistoryChart({ data, height = 300 }: MacroHistoryChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const [range, setRange] = usePersistedState<RangePreset>(
    MACRO_RANGE_STORAGE_KEY,
    "1y",
    sanitizeMacroRange
  );

  const visiblePoints = useMemo(() => {
    const pts = data.points ?? [];
    const opt = RANGE_OPTIONS.find((r) => r.id === range);
    if (!opt || opt.calendarDays === null || pts.length === 0) return pts;
    const latestDate = String(pts[pts.length - 1]?.date ?? "");
    const cutoff = subtractCalendarDays(latestDate, opt.calendarDays);
    if (!cutoff) return pts;
    const filtered = pts.filter((p) => String(p.date ?? "") >= cutoff);
    return filtered.length > 0 ? filtered : pts;
  }, [data.points, range]);

  const visibleSummary = useMemo(() => {
    const primaryKey = data.series[0]?.key;
    if (!primaryKey || visiblePoints.length === 0) return data.summary;
    const vals = visiblePoints
      .map((p) => Number(p[primaryKey]))
      .filter((v) => Number.isFinite(v));
    if (vals.length === 0) return data.summary;
    return {
      latest: vals[vals.length - 1],
      min: Math.min(...vals),
      max: Math.max(...vals),
      avg: vals.reduce((a, b) => a + b, 0) / vals.length,
      count: vals.length,
    };
  }, [data.series, data.summary, visiblePoints]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    if (!chartRef.current) {
      chartRef.current = echarts.init(el);
    }
    const chart = chartRef.current;

    const dates = visiblePoints.map((p) => String(p.date ?? ""));
    const unit = data.unit || "";

    const seriesOption: echarts.SeriesOption[] = data.series.map((s, idx) => {
      const vals = visiblePoints.map((p) => {
        const raw = p[s.key];
        const num = typeof raw === "number" ? raw : Number(raw);
        return Number.isFinite(num) ? num : null;
      });
      return {
        name: s.name,
        type: "line",
        data: vals,
        showSymbol: visiblePoints.length <= 45,
        symbolSize: 4,
        smooth: 0.15,
        lineStyle: {
          width: idx === 0 ? 2.2 : 1.5,
          color: s.color,
          type: s.style === "dashed" ? "dashed" : "solid",
        },
        itemStyle: { color: s.color },
        areaStyle: s.area
          ? {
              color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: `${s.color}38` },
                { offset: 1, color: `${s.color}04` },
              ]),
            }
          : undefined,
        markLine:
          idx === 0 && data.thresholds.length > 0
            ? {
                symbol: "none",
                silent: true,
                label: {
                  formatter: "{b}",
                  position: "insideEndTop",
                  color: "#94a3b8",
                  fontSize: 10,
                },
                data: data.thresholds.map((t) => ({
                  yAxis: t.value,
                  name: t.label,
                  lineStyle: { color: t.color, type: "dashed", width: 1, opacity: 0.55 },
                })),
              }
            : undefined,
      };
    });

    const option: echarts.EChartsOption = {
      backgroundColor: "transparent",
      animationDuration: 260,
      grid: { left: 48, right: 20, top: 34, bottom: 44 },
      legend: {
        top: 2,
        left: 8,
        textStyle: { color: "#cbd5e1", fontSize: 11 },
        itemWidth: 16,
        itemHeight: 8,
      },
      tooltip: {
        trigger: "axis",
        backgroundColor: "rgba(11, 19, 36, 0.96)",
        borderColor: "rgba(56, 189, 248, 0.35)",
        borderWidth: 1,
        textStyle: { color: "#e2e8f0", fontSize: 12 },
        axisPointer: {
          type: "cross",
          lineStyle: { color: "rgba(148, 163, 184, 0.45)", type: "dashed" },
          crossStyle: { color: "rgba(148, 163, 184, 0.35)" },
        },
        formatter: (rawParams: unknown) => {
          const list = Array.isArray(rawParams) ? rawParams : [];
          if (list.length === 0) return "";
          const idx = Number(list[0].dataIndex ?? 0);
          const pt = visiblePoints[idx] ?? {};
          const dateLabel = String(pt.date ?? list[0].axisValue ?? "");
          const lines: string[] = [
            `<div style="font-family: ui-monospace, monospace; font-weight: 600; margin-bottom: 4px; color: #f8fafc;">${dateLabel}</div>`,
          ];
          for (const item of list) {
            const v = Number(item.value);
            const formatted = Number.isFinite(v)
              ? unit === "%"
                ? `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`
                : `${v.toFixed(1)}`
              : "—";
            lines.push(
              `<div style="display:flex;align-items:center;justify-content:space-between;gap:14px;font-family:ui-monospace,monospace;">` +
                `<span style="display:inline-flex;align-items:center;gap:6px;font-family:sans-serif;color:#cbd5e1;">` +
                `<span style="width:8px;height:8px;border-radius:999px;background:${item.color};display:inline-block;"></span>` +
                `${item.seriesName}</span>` +
                `<strong style="color:#f8fafc;">${formatted}</strong></div>`
            );
          }
          const extraStatus = pt.status || pt.note || pt.description;
          if (extraStatus) {
            lines.push(
              `<div style="margin-top:5px;padding-top:4px;border-top:1px solid rgba(51,65,85,0.7);font-size:11px;color:#38bdf8;">${String(
                extraStatus
              )}</div>`
            );
          }
          return lines.join("");
        },
      },
      xAxis: {
        type: "category",
        data: dates,
        boundaryGap: false,
        axisLine: { lineStyle: { color: "#1e293b" } },
        axisLabel: { color: "#94a3b8", fontSize: 10 },
      },
      yAxis: {
        type: "value",
        min: data.y_min !== null ? data.y_min : (v) => Math.floor(v.min - (v.max - v.min) * 0.12),
        max: data.y_max !== null ? data.y_max : (v) => Math.ceil(v.max + (v.max - v.min) * 0.12),
        axisLabel: {
          color: "#94a3b8",
          fontSize: 10,
          formatter: (val: number) => (unit === "%" ? `${val}%` : `${val}`),
        },
        splitLine: { lineStyle: { color: "rgba(30, 41, 59, 0.7)" } },
      },
      dataZoom: [
        { type: "inside", xAxisIndex: 0 },
        {
          type: "slider",
          xAxisIndex: 0,
          height: 18,
          bottom: 4,
          borderColor: "rgba(51, 65, 85, 0.6)",
          backgroundColor: "rgba(15, 23, 42, 0.7)",
          fillerColor: "rgba(56, 189, 248, 0.18)",
          handleStyle: { color: "#38bdf8", borderColor: "#082f49" },
          textStyle: { color: "#94a3b8", fontSize: 10 },
        },
      ],
      series: seriesOption,
    };

    chart.setOption(option, true);

    const observer = new ResizeObserver(() => {
      chart.resize();
    });
    observer.observe(el);

    return () => {
      observer.disconnect();
    };
  }, [data, visiblePoints]);

  useEffect(() => {
    return () => {
      chartRef.current?.dispose();
      chartRef.current = null;
    };
  }, []);

  if (visiblePoints.length === 0) {
    return (
      <div className="rounded-lg border border-slate-800/80 bg-[#0b1120] py-12 text-center text-xs text-slate-500">
        暂无该区间内的历史走势数据
      </div>
    );
  }

  return (
    <div className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
        <div className="flex flex-wrap items-center gap-2 font-mono-num">
          <span className="px-2 py-0.5 rounded bg-slate-900/90 border border-slate-800 text-slate-300">
            最新 <strong className="text-cyan-300">{formatUnitVal(visibleSummary.latest, data.unit)}</strong>
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900/90 border border-slate-800 text-slate-400">
            区间最高 <strong className="text-rose-300">{formatUnitVal(visibleSummary.max, data.unit)}</strong>
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900/90 border border-slate-800 text-slate-400">
            区间最低 <strong className="text-emerald-300">{formatUnitVal(visibleSummary.min, data.unit)}</strong>
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900/90 border border-slate-800 text-slate-400">
            均值 <strong className="text-slate-200">{formatUnitVal(visibleSummary.avg, data.unit)}</strong>
          </span>
          <span className="text-slate-500">{visibleSummary.count} 个样本日</span>
        </div>

        <div className="inline-flex rounded-lg bg-slate-950 p-0.5 border border-slate-800 text-[11px]">
          {RANGE_OPTIONS.map((opt) => (
            <button
              key={opt.id}
              type="button"
              onClick={() => setRange(opt.id)}
              className={`px-2 py-0.5 rounded-md font-medium transition cursor-pointer ${
                range === opt.id
                  ? "bg-slate-800 text-cyan-300"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      <div className="rounded-xl border border-slate-800/80 bg-[#0b1120] px-2 py-2">
        <div ref={containerRef} style={{ height }} className="w-full" />
      </div>
    </div>
  );
}
