import { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type LogicalRange,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { Eye, EyeOff, Maximize2 } from "lucide-react";
import type { BarPoint, FillRecord, IndicatorSeriesData } from "../../types/api";

const EMPTY_FILLS: FillRecord[] = [];
const EMPTY_INDICATORS: Record<string, IndicatorSeriesData> = {};

interface KlineChartProps {
  symbol: string;
  symbolName?: string;
  period: string;
  timezone?: string;
  bars: BarPoint[];
  fills?: FillRecord[];
  indicators?: Record<string, IndicatorSeriesData>;
  focusTime?: number | null;
  height?: number;
}

const OVERLAY_COLORS = [
  "#38bdf8", // cyan
  "#f59e0b", // amber
  "#a78bfa", // violet
  "#2dd4bf", // teal
  "#fb7185", // rose
];

function formatBarTime(epochSec: number, tz?: string): string {
  const d = new Date(epochSec * 1000);
  try {
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(d);
  } catch {
    return d.toISOString().slice(0, 16).replace("T", " ");
  }
}

export function KlineChart({
  symbol,
  symbolName,
  period,
  timezone,
  bars,
  fills = EMPTY_FILLS,
  indicators = EMPTY_INDICATORS,
  focusTime = null,
  height = 500,
}: KlineChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const lastSeriesKeyRef = useRef<string | null>(null);
  const savedRangeRef = useRef<LogicalRange | null>(null);
  const [showMarkers, setShowMarkers] = useState(true);
  const [showIndicators, setShowIndicators] = useState(true);
  const [hoverBar, setHoverBar] = useState<BarPoint | null>(null);

  const firstBarTime = bars.length > 0 ? bars[0].time : "";
  const lastBarTime = bars.length > 0 ? bars[bars.length - 1].time : "";
  const seriesKey = `${symbol}|${period}|${bars.length}|${firstBarTime}|${lastBarTime}`;

  const barMap = useMemo(() => {
    const map = new Map<number, BarPoint>();
    for (const b of bars) map.set(b.time, b);
    return map;
  }, [bars]);

  const indicatorEntries = useMemo(() => Object.entries(indicators), [indicators]);
  const mainIndicators = useMemo(
    () => indicatorEntries.filter(([, v]) => v.pane === "main" && v.points.length > 0),
    [indicatorEntries]
  );
  const subIndicators = useMemo(
    () => indicatorEntries.filter(([, v]) => v.pane === "sub" && v.points.length > 0),
    [indicatorEntries]
  );

  const activeBar = hoverBar ?? (bars.length > 0 ? bars[bars.length - 1] : null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || bars.length === 0) return;

    const hasSubPane = showIndicators && subIndicators.length > 0;
    const totalHeight = hasSubPane ? Math.max(height, 540) : height;

    const chart = createChart(el, {
      width: el.clientWidth,
      height: totalHeight,
      layout: {
        background: { type: ColorType.Solid, color: "#0b1120" },
        textColor: "#94a3b8",
        fontFamily: '"JetBrains Mono", "SF Mono", ui-monospace, monospace',
        fontSize: 11,
        panes: {
          separatorColor: "rgba(148, 163, 184, 0.14)",
          separatorHoverColor: "rgba(56, 189, 248, 0.35)",
          enableResize: true,
        },
      },
      grid: {
        vertLines: { color: "rgba(148, 163, 184, 0.06)" },
        horzLines: { color: "rgba(148, 163, 184, 0.06)" },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: {
          color: "rgba(56, 189, 248, 0.45)",
          width: 1,
          style: LineStyle.Dashed,
          labelBackgroundColor: "#1e293b",
        },
        horzLine: {
          color: "rgba(56, 189, 248, 0.45)",
          width: 1,
          style: LineStyle.Dashed,
          labelBackgroundColor: "#1e293b",
        },
      },
      rightPriceScale: {
        borderColor: "rgba(148, 163, 184, 0.14)",
        scaleMargins: { top: 0.08, bottom: 0.08 },
      },
      timeScale: {
        borderColor: "rgba(148, 163, 184, 0.14)",
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 8,
        barSpacing: bars.length > 1000 ? 5 : 8,
      },
      localization: {
        timeFormatter: (t: Time) => {
          if (typeof t === "number") return formatBarTime(t, timezone);
          return String(t);
        },
      },
    });
    chartRef.current = chart;

    // Pane 0: Candlestick
    const candleSeries = chart.addSeries(
      CandlestickSeries,
      {
        upColor: "#10b981",
        downColor: "#f43f5e",
        borderVisible: false,
        wickUpColor: "#10b981",
        wickDownColor: "#f43f5e",
      },
      0
    );

    candleSeries.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
      }))
    );

    // Main overlays on Pane 0
    if (showIndicators) {
      mainIndicators.forEach(([name, data], idx) => {
        const lowerName = name.toLowerCase();
        const isBandEdge =
          lowerName.includes("upper") ||
          lowerName.includes("lower") ||
          lowerName.startsWith("orb_") ||
          lowerName.startsWith("dc_");
        const color = OVERLAY_COLORS[idx % OVERLAY_COLORS.length];
        const line = chart.addSeries(
          LineSeries,
          {
            color,
            lineWidth: isBandEdge ? 1 : 2,
            lineStyle: isBandEdge ? LineStyle.Dashed : LineStyle.Solid,
            priceLineVisible: false,
            lastValueVisible: true,
            title: name.toUpperCase(),
          },
          0
        );
        line.setData(
          data.points.map((p) => ({
            time: p.time as UTCTimestamp,
            value: p.value,
          }))
        );
      });
    }

    // Trade execution markers on Pane 0
    if (showMarkers && fills.length > 0) {
      const sortedFills = [...fills].sort((a, b) => a.time - b.time);
      const markers: SeriesMarker<Time>[] = sortedFills.map((f) => ({
        time: f.time as UTCTimestamp,
        position: f.side === "BUY" ? "belowBar" : "aboveBar",
        color: f.side === "BUY" ? "#10b981" : "#f43f5e",
        shape: f.side === "BUY" ? "arrowUp" : "arrowDown",
        text: `${f.side === "BUY" ? "B" : "S"} @${f.price.toFixed(2)}`,
      }));
      createSeriesMarkers(candleSeries, markers);
    }

    // Pane 1: Volume Histogram
    const volumeSeries = chart.addSeries(
      HistogramSeries,
      {
        priceFormat: { type: "volume" },
        priceLineVisible: false,
        lastValueVisible: false,
      },
      1
    );
    volumeSeries.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        value: b.volume,
        color: b.close >= b.open ? "rgba(16, 185, 129, 0.42)" : "rgba(244, 63, 94, 0.42)",
      }))
    );

    // Pane 2: Sub-pane oscillator (RSI / vol_ratio)
    if (hasSubPane) {
      subIndicators.forEach(([name, data], idx) => {
        const subLine = chart.addSeries(
          LineSeries,
          {
            color: idx === 0 ? "#c084fc" : "#38bdf8",
            lineWidth: 2,
            priceLineVisible: false,
            lastValueVisible: true,
            title: name.toUpperCase(),
          },
          2
        );
        subLine.setData(
          data.points.map((p) => ({
            time: p.time as UTCTimestamp,
            value: p.value,
          }))
        );
        const lowerSub = name.toLowerCase();
        if (lowerSub.startsWith("rsi")) {
          subLine.createPriceLine({
            price: 70,
            color: "rgba(244, 63, 94, 0.45)",
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "70",
          });
          subLine.createPriceLine({
            price: 30,
            color: "rgba(16, 185, 129, 0.45)",
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "30",
          });
        } else if (lowerSub.startsWith("mfi")) {
          subLine.createPriceLine({
            price: 80,
            color: "rgba(244, 63, 94, 0.45)",
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "80",
          });
          subLine.createPriceLine({
            price: 20,
            color: "rgba(16, 185, 129, 0.45)",
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "20",
          });
        } else if (lowerSub === "cmf") {
          subLine.createPriceLine({
            price: 0,
            color: "rgba(148, 163, 184, 0.4)",
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "0",
          });
        }
      });
    }

    // Configure pane heights proportionally
    const panes = chart.panes();
    if (panes.length >= 2) {
      panes[1].setHeight(92);
    }
    if (panes.length >= 3) {
      panes[2].setHeight(110);
    }

    // Preserve user zoom/pan when rebuilding the same series (e.g. toggling indicators/markers or adjust mode);
    // otherwise initialize to last ~240 bars for intraday clarity, or fit all if smaller.
    const isSameSeries = lastSeriesKeyRef.current === seriesKey;
    lastSeriesKeyRef.current = seriesKey;
    if (isSameSeries && savedRangeRef.current) {
      chart.timeScale().setVisibleLogicalRange(savedRangeRef.current);
    } else {
      savedRangeRef.current = null;
      if (bars.length > 260) {
        chart.timeScale().setVisibleLogicalRange({
          from: bars.length - 240,
          to: bars.length + 6,
        });
      } else {
        chart.timeScale().fitContent();
      }
    }

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || typeof param.time !== "number") {
        setHoverBar((prev) => (prev === null ? prev : null));
        return;
      }
      const found = barMap.get(param.time) ?? null;
      setHoverBar((prev) => (prev?.time === found?.time ? prev : found));
    });

    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.width > 0) {
          chart.applyOptions({ width: entry.contentRect.width });
        }
      }
    });
    observer.observe(el);

    return () => {
      const currentRange = chart.timeScale().getVisibleLogicalRange();
      if (currentRange) {
        savedRangeRef.current = currentRange;
      }
      observer.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [seriesKey, bars, fills, mainIndicators, subIndicators, showIndicators, showMarkers, timezone, height, barMap]);

  // Smooth jump to clicked trade/signal timestamp
  useEffect(() => {
    if (!focusTime || !chartRef.current || bars.length === 0) return;
    let targetIdx = bars.findIndex((b) => b.time >= focusTime);
    if (targetIdx < 0) targetIdx = bars.length - 1;
    const halfWin = 60;
    chartRef.current.timeScale().setVisibleLogicalRange({
      from: Math.max(0, targetIdx - halfWin),
      to: Math.min(bars.length + 4, targetIdx + halfWin),
    });
  }, [focusTime, bars]);

  const changePct =
    activeBar && activeBar.open > 0
      ? ((activeBar.close - activeBar.open) / activeBar.open) * 100
      : 0;

  return (
    <div className="relative flex flex-col rounded-xl border border-slate-800/80 bg-[#0b1120] overflow-hidden">
      {/* Top Legend & Controls HUD */}
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 border-b border-slate-800/70 bg-slate-900/50">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-slate-100 tracking-wide font-mono-num">{symbol}</span>
            {symbolName && (
              <span className="text-slate-300 font-medium">{symbolName}</span>
            )}
            <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 font-mono-num text-[11px]">
              {period}
            </span>
            {timezone && (
              <span className="text-slate-500 text-[11px]">{timezone}</span>
            )}
          </div>

          {activeBar && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono-num text-[11px]">
              <span className="text-slate-400">{formatBarTime(activeBar.time, timezone)}</span>
              <span className="text-slate-400">
                O <strong className="text-slate-200 font-medium">{activeBar.open.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                H <strong className="text-emerald-400 font-medium">{activeBar.high.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                L <strong className="text-rose-400 font-medium">{activeBar.low.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                C{" "}
                <strong className={changePct >= 0 ? "text-emerald-400 font-medium" : "text-rose-400 font-medium"}>
                  {activeBar.close.toFixed(3)} ({changePct >= 0 ? "+" : ""}
                  {changePct.toFixed(2)}%)
                </strong>
              </span>
              <span className="text-slate-400">
                V <strong className="text-slate-300 font-medium">{activeBar.volume.toLocaleString()}</strong>
              </span>
            </div>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          {indicatorEntries.length > 0 && (
            <button
              type="button"
              onClick={() => setShowIndicators((v) => !v)}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-medium border transition ${
                showIndicators
                  ? "bg-cyan-500/15 text-cyan-300 border-cyan-500/30"
                  : "bg-slate-800/70 text-slate-400 border-slate-700/60 hover:text-slate-200"
              }`}
            >
              {showIndicators ? <Eye className="w-3 h-3" /> : <EyeOff className="w-3 h-3" />}
              指标 ({indicatorEntries.length})
            </button>
          )}
          {fills.length > 0 && (
            <button
              type="button"
              onClick={() => setShowMarkers((v) => !v)}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-medium border transition ${
                showMarkers
                  ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                  : "bg-slate-800/70 text-slate-400 border-slate-700/60 hover:text-slate-200"
              }`}
            >
              买卖点 ({fills.length})
            </button>
          )}
          <button
            type="button"
            onClick={() => chartRef.current?.timeScale().fitContent()}
            className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] bg-slate-800/70 text-slate-300 border border-slate-700/60 hover:bg-slate-700/70 transition"
            title="自适应全部区间"
          >
            <Maximize2 className="w-3 h-3" />
            全览
          </button>
        </div>
      </div>

      {/* Indicator Color Chips */}
      {showIndicators && mainIndicators.length > 0 && (
        <div className="flex flex-wrap items-center gap-3 px-4 py-1.5 bg-[#0b1120] border-b border-slate-800/40 text-[11px] font-mono-num">
          {mainIndicators.map(([name], idx) => (
            <span key={name} className="inline-flex items-center gap-1.5 text-slate-300">
              <span
                className="w-2.5 h-0.5 rounded-full"
                style={{ backgroundColor: OVERLAY_COLORS[idx % OVERLAY_COLORS.length] }}
              />
              {name.toUpperCase()}
            </span>
          ))}
          {subIndicators.map(([name], idx) => (
            <span key={name} className="inline-flex items-center gap-1.5 text-slate-400">
              <span
                className="w-2.5 h-0.5 rounded-full"
                style={{ backgroundColor: idx === 0 ? "#c084fc" : "#38bdf8" }}
              />
              [副图] {name.toUpperCase()}
            </span>
          ))}
        </div>
      )}

      {bars.length === 0 ? (
        <div className="flex items-center justify-center h-[360px] text-sm text-slate-500">
          暂无 K 线数据
        </div>
      ) : (
        <div ref={containerRef} className="w-full" />
      )}
    </div>
  );
}
