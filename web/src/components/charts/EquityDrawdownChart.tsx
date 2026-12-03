import { useMemo } from "react";
import * as echarts from "echarts";
import { DISPLAY_TIMEZONE, formatInTimeZone } from "../../lib/date";
import {
  MARKET_DOWN_HEX,
  MARKET_DOWN_LIGHT_HEX,
  MARKET_DRAWDOWN_AREA_BOTTOM,
  MARKET_DRAWDOWN_AREA_TOP,
} from "../../lib/marketColors";
import type { EquityPoint } from "../../types/api";
import { EChartBox } from "./EChartBox";

interface EquityDrawdownChartProps {
  equityCurve: EquityPoint[];
  initialCapital: number;
  height?: number;
}

export function EquityDrawdownChart({
  equityCurve,
  initialCapital,
  height = 330,
}: EquityDrawdownChartProps) {
  const option = useMemo<echarts.EChartsOption>(() => {
    const labels = equityCurve.map((p) =>
      formatInTimeZone(p.timestamp, DISPLAY_TIMEZONE, "MM/DD HH:mm")
    );
    const eqVals = equityCurve.map((p) => p.equity);
    const bhVals = equityCurve.map((p) => p.benchmark_equity);
    const ddVals = equityCurve.map((p) => -Math.abs(p.drawdown_pct));

    return {
      backgroundColor: "transparent",
      animationDuration: 350,
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross", lineStyle: { color: "rgba(56,189,248,0.4)" } },
        backgroundColor: "rgba(15, 23, 42, 0.95)",
        borderColor: "rgba(148, 163, 184, 0.25)",
        textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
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
        { left: 64, right: 20, top: 34, height: "54%" },
        { left: 64, right: 20, top: "70%", height: "21%" },
      ],
      xAxis: [
        {
          type: "category",
          data: labels,
          boundaryGap: false,
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
          axisLabel: { show: false },
          axisTick: { show: false },
        },
        {
          type: "category",
          gridIndex: 1,
          data: labels,
          boundaryGap: false,
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.16)" } },
          axisLabel: { color: "#64748b", fontSize: 10, hideOverlap: true },
        },
      ],
      yAxis: [
        {
          type: "value",
          scale: true,
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: {
            color: "#94a3b8",
            fontSize: 10,
            formatter: (v: number) => `${(v / 1000).toFixed(1)}k`,
          },
        },
        {
          type: "value",
          gridIndex: 1,
          max: 0,
          splitNumber: 2,
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: {
            color: MARKET_DOWN_LIGHT_HEX,
            fontSize: 10,
            formatter: (v: number) => `${v.toFixed(1)}%`,
          },
        },
      ],
      series: [
        {
          name: "策略净值",
          type: "line",
          data: eqVals,
          showSymbol: false,
          smooth: false,
          lineStyle: { color: "#38bdf8", width: 2 },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: "rgba(56, 189, 248, 0.28)" },
              { offset: 1, color: "rgba(56, 189, 248, 0.01)" },
            ]),
          },
          markLine: {
            silent: true,
            symbol: "none",
            lineStyle: { color: "rgba(148,163,184,0.25)", type: "dotted" },
            label: { show: false },
            data: [{ yAxis: initialCapital }],
          },
        },
        {
          name: "买入持有基准",
          type: "line",
          data: bhVals,
          showSymbol: false,
          lineStyle: { color: "#64748b", width: 1.5, type: "dashed" },
        },
        {
          name: "水下回撤 (%)",
          type: "line",
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: ddVals,
          showSymbol: false,
          lineStyle: { color: MARKET_DOWN_HEX, width: 1.2 },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: MARKET_DRAWDOWN_AREA_TOP },
              { offset: 1, color: MARKET_DRAWDOWN_AREA_BOTTOM },
            ]),
          },
        },
      ],
    };
  }, [equityCurve, initialCapital]);

  return (
    <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
      <div className="flex items-center justify-between mb-2">
        <h3 className="text-sm font-semibold text-slate-100">净值曲线 & 水下回撤</h3>
        <span className="text-[11px] text-slate-500 font-mono-num">
          {equityCurve.length.toLocaleString()} pts
        </span>
      </div>
      <EChartBox option={option} height={height} />
    </div>
  );
}
