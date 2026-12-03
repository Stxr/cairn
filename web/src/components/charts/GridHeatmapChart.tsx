import { useMemo } from "react";
import type * as echarts from "echarts";
import {
  MARKET_DOWN_HEX,
  MARKET_DOWN_LIGHT_HEX,
  MARKET_UP_HEX,
  marketValueColorHex,
} from "../../lib/marketColors";
import type { GridCell, GridSearchResponse } from "../../types/api";
import { EChartBox } from "./EChartBox";

interface GridHeatmapChartProps {
  result: GridSearchResponse;
  metricLabel: string;
  onSelectCell?: (cell: GridCell) => void;
  height?: number;
}

function getMetricValue(cell: GridCell, metric: string): number {
  const val = (cell as unknown as Record<string, unknown>)[metric];
  return typeof val === "number" ? val : cell.sharpe_ratio;
}

export function GridHeatmapChart({
  result,
  metricLabel,
  onSelectCell,
  height = 380,
}: GridHeatmapChartProps) {
  const is2D = Boolean(result.y_param && result.y_values.length > 0);

  const cellLookup = useMemo(() => {
    const map = new Map<string, GridCell>();
    for (const c of result.cells) {
      map.set(`${c.x_value}::${c.y_value ?? ""}`, c);
    }
    return map;
  }, [result.cells]);

  const option = useMemo<echarts.EChartsOption>(() => {
    const vals = result.cells.map((c) => getMetricValue(c, result.metric));
    const minVal = vals.length ? Math.min(...vals) : -1;
    const maxVal = vals.length ? Math.max(...vals) : 1;
    const lowerIsBetter = result.metric === "max_drawdown_pct";

    if (!is2D) {
      const sortedX = [...result.x_values];
      return {
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15, 23, 42, 0.95)",
          borderColor: "rgba(148, 163, 184, 0.25)",
          textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
        },
        grid: { left: 60, right: 24, top: 32, bottom: 48 },
        xAxis: {
          type: "category",
          name: result.x_param,
          nameLocation: "middle",
          nameGap: 30,
          nameTextStyle: { color: "#94a3b8", fontSize: 12 },
          data: sortedX.map(String),
          axisLine: { lineStyle: { color: "rgba(148,163,184,0.2)" } },
          axisLabel: { color: "#94a3b8" },
        },
        yAxis: {
          type: "value",
          name: metricLabel,
          nameTextStyle: { color: "#94a3b8", fontSize: 11 },
          splitLine: { lineStyle: { color: "rgba(148,163,184,0.08)" } },
          axisLabel: { color: "#94a3b8" },
        },
        series: [
          {
            name: metricLabel,
            type: "bar",
            barMaxWidth: 36,
            data: sortedX.map((xv) => {
              const cell = cellLookup.get(`${xv}::`);
              const v = cell ? getMetricValue(cell, result.metric) : 0;
              return {
                value: v,
                itemStyle: {
                  color: v >= 0 && !lowerIsBetter ? MARKET_UP_HEX : lowerIsBetter ? "#38bdf8" : MARKET_DOWN_HEX,
                  borderRadius: [5, 5, 0, 0],
                },
              };
            }),
          },
        ],
      };
    }

    const xLabels = result.x_values.map(String);
    const yLabels = result.y_values.map(String);
    const heatData: [number, number, number][] = [];

    result.x_values.forEach((xv, xi) => {
      result.y_values.forEach((yv, yi) => {
        const cell = cellLookup.get(`${xv}::${yv}`);
        if (cell) {
          heatData.push([xi, yi, Number(getMetricValue(cell, result.metric).toFixed(2))]);
        }
      });
    });

    const palette = lowerIsBetter
      ? ["#fb7185", "#38bdf8", "#1e293b", "#059669"]
      : ["#059669", "#1e293b", "#e11d48", "#fb7185"];

    return {
      backgroundColor: "transparent",
      tooltip: {
        position: "top",
        backgroundColor: "rgba(15, 23, 42, 0.96)",
        borderColor: "rgba(56, 189, 248, 0.35)",
        textStyle: { color: "#e2e8f0", fontSize: 12, fontFamily: "JetBrains Mono, monospace" },
        formatter: (params: unknown) => {
          const p = params as { value?: [number, number, number] };
          if (!p.value) return "";
          const xv = result.x_values[p.value[0]];
          const yv = result.y_values[p.value[1]];
          const cell = cellLookup.get(`${xv}::${yv}`);
          if (!cell) return "";
          return `<div>
            <div style="color:#38bdf8;font-weight:600;margin-bottom:4px;">${result.x_param}=${xv} · ${result.y_param}=${yv}</div>
            <div>收益: <strong style="color:${marketValueColorHex(cell.total_return_pct)}">${cell.total_return_pct >= 0 ? "+" : ""}${cell.total_return_pct.toFixed(2)}%</strong> | 夏普: <strong>${cell.sharpe_ratio.toFixed(2)}</strong></div>
            <div>最大回撤: <span style="color:${MARKET_DOWN_LIGHT_HEX}">-${cell.max_drawdown_pct.toFixed(2)}%</span> | 胜率: ${cell.win_rate_pct.toFixed(1)}% (${cell.closed_round_trips}笔)</div>
            <div style="color:#94a3b8;font-size:11px;margin-top:4px;">点击该格子即可在回测工作台展开详情</div>
          </div>`;
        },
      },
      grid: { left: 72, right: 24, top: 24, bottom: 72 },
      xAxis: {
        type: "category",
        name: result.x_param,
        nameLocation: "middle",
        nameGap: 28,
        nameTextStyle: { color: "#94a3b8", fontSize: 12 },
        data: xLabels,
        splitArea: { show: true, areaStyle: { color: ["rgba(15,23,42,0.4)", "rgba(15,23,42,0.2)"] } },
        axisLabel: { color: "#cbd5e1", fontFamily: "JetBrains Mono, monospace", fontSize: 11 },
      },
      yAxis: {
        type: "category",
        name: result.y_param ?? "",
        nameTextStyle: { color: "#94a3b8", fontSize: 12 },
        data: yLabels,
        splitArea: { show: true, areaStyle: { color: ["rgba(15,23,42,0.4)", "rgba(15,23,42,0.2)"] } },
        axisLabel: { color: "#cbd5e1", fontFamily: "JetBrains Mono, monospace", fontSize: 11 },
      },
      visualMap: {
        min: minVal === maxVal ? minVal - 1 : minVal,
        max: minVal === maxVal ? maxVal + 1 : maxVal,
        calculable: true,
        orient: "horizontal",
        left: "center",
        bottom: 4,
        itemHeight: 160,
        textStyle: { color: "#94a3b8", fontSize: 11 },
        inRange: { color: palette },
      },
      series: [
        {
          name: metricLabel,
          type: "heatmap",
          data: heatData,
          label: {
            show: heatData.length <= 120,
            color: "#f8fafc",
            fontSize: 10,
            fontFamily: "JetBrains Mono, monospace",
          },
          emphasis: {
            itemStyle: {
              shadowBlur: 12,
              shadowColor: "rgba(56, 189, 248, 0.55)",
              borderColor: "#38bdf8",
              borderWidth: 2,
            },
          },
        },
      ],
    };
  }, [result, is2D, cellLookup, metricLabel]);

  const handleClick = (params: unknown) => {
    if (!onSelectCell) return;
    const p = params as { value?: [number, number, number]; dataIndex?: number };
    if (is2D && Array.isArray(p.value)) {
      const xv = result.x_values[p.value[0]];
      const yv = result.y_values[p.value[1]];
      const cell = cellLookup.get(`${xv}::${yv}`);
      if (cell) onSelectCell(cell);
    } else if (!is2D && typeof p.dataIndex === "number") {
      const xv = result.x_values[p.dataIndex];
      const cell = cellLookup.get(`${xv}::`);
      if (cell) onSelectCell(cell);
    }
  };

  return (
    <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-100">
            {is2D ? `参数平面热力图 (${result.x_param} × ${result.y_param})` : `单参数扫描柱状图 (${result.x_param})`}
          </h3>
          <p className="text-[11px] text-slate-500">
            寻优指标: {metricLabel} · 有效评估 {result.evaluated_combinations} / {result.total_combinations} 组 · 耗时{" "}
            {result.elapsed_ms}ms（点击任意格子可一键载入回测工作台）
          </p>
        </div>
      </div>
      <EChartBox option={option} height={height} onClick={handleClick} />
    </div>
  );
}
