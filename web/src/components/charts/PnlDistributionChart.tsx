import { useMemo, useState } from "react";
import type * as echarts from "echarts";
import { marketValueColorHex } from "../../lib/marketColors";
import type { DailyReturnPoint, RoundTripRecord } from "../../types/api";
import { EChartBox } from "./EChartBox";

interface PnlDistributionChartProps {
  roundTrips: RoundTripRecord[];
  dailyReturns: DailyReturnPoint[];
  height?: number;
}

export function PnlDistributionChart({
  roundTrips,
  dailyReturns,
  height = 330,
}: PnlDistributionChartProps) {
  const [mode, setMode] = useState<"roundtrips" | "daily">("roundtrips");

  const option = useMemo<echarts.EChartsOption>(() => {
    if (mode === "daily") {
      return {
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15, 23, 42, 0.95)",
          borderColor: "rgba(148, 163, 184, 0.25)",
          textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
          valueFormatter: (val) => `${Number(val) >= 0 ? "+" : ""}${Number(val).toFixed(2)}%`,
        },
        grid: { left: 48, right: 16, top: 20, bottom: 34 },
        xAxis: {
          type: "category",
          data: dailyReturns.map((d) => d.date.slice(5)),
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
          axisLabel: { color: "#64748b", fontSize: 10 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: { color: "#94a3b8", fontSize: 10, formatter: (v: number) => `${v}%` },
        },
        series: [
          {
            name: "日收益率",
            type: "bar",
            barMaxWidth: 24,
            data: dailyReturns.map((d) => ({
              value: d.return_pct,
              itemStyle: {
                color: marketValueColorHex(d.return_pct),
                borderRadius: d.return_pct >= 0 ? [4, 4, 0, 0] : [0, 0, 4, 4],
              },
            })),
          },
        ],
      };
    }

    return {
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        backgroundColor: "rgba(15, 23, 42, 0.95)",
        borderColor: "rgba(148, 163, 184, 0.25)",
        textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
        formatter: (params: unknown) => {
          const arr = Array.isArray(params) ? params : [params];
          const first = arr[0] as { dataIndex?: number };
          const rt = first?.dataIndex !== undefined ? roundTrips[first.dataIndex] : undefined;
          if (!rt) return "";
          const sign = rt.pnl >= 0 ? "+" : "";
          return `<div>
            <div style="color:#94a3b8;margin-bottom:4px;">回合 #${(first.dataIndex ?? 0) + 1}</div>
            <div>净盈亏: <strong style="color:${marketValueColorHex(rt.pnl)}">${sign}${rt.pnl.toFixed(2)} (${sign}${rt.return_pct.toFixed(2)}%)</strong></div>
            <div>持仓: ${rt.holding_minutes.toFixed(0)} min · 费用: ${rt.fees.toFixed(2)}</div>
          </div>`;
        },
      },
      grid: { left: 54, right: 16, top: 20, bottom: 34 },
      xAxis: {
        type: "category",
        data: roundTrips.map((_, i) => `#${i + 1}`),
        axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
        axisLabel: { color: "#64748b", fontSize: 10 },
      },
      yAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
        axisLabel: { color: "#94a3b8", fontSize: 10 },
      },
      series: [
        {
          name: "单笔净盈亏",
          type: "bar",
          barMaxWidth: 22,
          data: roundTrips.map((rt) => ({
            value: rt.pnl,
            itemStyle: {
              color: marketValueColorHex(rt.pnl),
              borderRadius: rt.pnl >= 0 ? [4, 4, 0, 0] : [0, 0, 4, 4],
            },
          })),
        },
      ],
    };
  }, [mode, roundTrips, dailyReturns]);

  return (
    <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
      <div className="flex items-center justify-between mb-2">
        <h3 className="text-sm font-semibold text-slate-100">收益归因分布</h3>
        <div className="inline-flex rounded-lg bg-slate-900/90 p-0.5 border border-slate-800">
          <button
            type="button"
            onClick={() => setMode("roundtrips")}
            className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
              mode === "roundtrips" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
            }`}
          >
            单笔盈亏 ({roundTrips.length})
          </button>
          <button
            type="button"
            onClick={() => setMode("daily")}
            className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
              mode === "daily" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
            }`}
          >
            日收益 ({dailyReturns.length})
          </button>
        </div>
      </div>

      {mode === "roundtrips" && roundTrips.length === 0 ? (
        <div style={{ height }} className="flex items-center justify-center text-xs text-slate-500">
          当前区间暂无已平仓完整交易回合
        </div>
      ) : (
        <EChartBox option={option} height={height} />
      )}
    </div>
  );
}
