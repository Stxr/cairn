import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  TickMarkType,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type Logical,
  type LogicalRange,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { BoxSelect, Check, Eye, EyeOff, Maximize2, X } from "lucide-react";
import { DISPLAY_TIMEZONE, DISPLAY_TIMEZONE_LABEL, formatInTimeZone } from "../../lib/date";
import { getIndicatorHelp } from "../../lib/glossary";
import {
  MARKET_DOWN_HEX,
  MARKET_DOWN_HIST_RGBA,
  MARKET_DOWN_TEXT,
  MARKET_DOWN_VOLUME_RGBA,
  MARKET_UP_HEX,
  MARKET_UP_HIST_RGBA,
  MARKET_UP_TEXT,
  MARKET_UP_VOLUME_RGBA,
  marketSideHex,
  marketTextClass,
  marketValueColorHex,
} from "../../lib/marketColors";
import type { BarPoint, FillRecord, IndicatorSeriesData } from "../../types/api";
import { HelpPopover } from "../ui/HelpPopover";

const EMPTY_FILLS: FillRecord[] = [];
const EMPTY_INDICATORS: Record<string, IndicatorSeriesData> = {};
const VOL_SERIES_KEY = "__vol__";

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
  showVolume?: boolean;
  /** Optional callback invoked when user draws a date-range box on the K-line chart. */
  onSelectDateRange?: (startIso: string, endIso: string) => void;
}

const OVERLAY_COLORS = [
  "#38bdf8", // cyan
  "#f59e0b", // amber
  "#a78bfa", // violet
  "#2dd4bf", // teal
  "#fb7185", // rose
  "#eab308", // yellow
];

const SUB_COLORS = ["#c084fc", "#38bdf8", "#f59e0b", "#2dd4bf", "#f472b6"];

function inferSubGroup(name: string, explicitGroup?: string): string {
  if (explicitGroup) return explicitGroup.toLowerCase();
  const low = name.toLowerCase();
  if (low.startsWith("macd")) return "macd";
  if (low.startsWith("kdj")) return "kdj";
  if (low.startsWith("rsi")) return "rsi";
  if (low.startsWith("mfi")) return "mfi";
  if (low.startsWith("rvol") || low === "vol_ratio") return "rvol";
  if (low.startsWith("cmf")) return "cmf";
  if (low.startsWith("obv")) return "obv";
  return low;
}

function subGroupLabel(group: string): string {
  switch (group) {
    case "macd":
      return "MACD";
    case "kdj":
      return "KDJ";
    case "rsi":
      return "RSI";
    case "mfi":
      return "MFI";
    case "rvol":
      return "量比";
    case "cmf":
      return "CMF";
    case "obv":
      return "OBV";
    default:
      return group.toUpperCase();
  }
}

function formatBarTime(epochSec: number, period?: string): string {
  const fmt = period === "day" ? "YYYY/MM/DD" : "YYYY/MM/DD HH:mm";
  return formatInTimeZone(epochSec, DISPLAY_TIMEZONE, fmt);
}

function formatAxisTickMark(time: Time, tickMarkType: TickMarkType): string {
  if (typeof time !== "number") return String(time);
  switch (tickMarkType) {
    case TickMarkType.Year:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "YYYY");
    case TickMarkType.Month:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "YYYY/MM");
    case TickMarkType.DayOfMonth:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "MM/DD");
    case TickMarkType.Time:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "HH:mm");
    case TickMarkType.TimeWithSeconds:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "HH:mm:ss");
    default:
      return formatInTimeZone(time, DISPLAY_TIMEZONE, "MM/DD HH:mm");
  }
}

function formatIndicatorVal(name: string, val: number): string {
  const low = name.toLowerCase();
  if (low.startsWith("vol_ma")) {
    if (Math.abs(val) >= 1_000_000) return `${(val / 1_000_000).toFixed(2)}M`;
    if (Math.abs(val) >= 1_000) return `${(val / 1_000).toFixed(1)}K`;
    return val.toFixed(0);
  }
  if (Math.abs(val) >= 1000) return val.toFixed(2);
  if (Math.abs(val) >= 10) return val.toFixed(2);
  return val.toFixed(3);
}

interface HoverState {
  bar: BarPoint;
  x: number;
  y: number;
  chartW: number;
  chartH: number;
}

function formatCompactVolume(vol: number): string {
  const abs = Math.abs(vol);
  if (abs >= 1_000_000_000) return `${(vol / 1_000_000_000).toFixed(2)}B`;
  if (abs >= 1_000_000) return `${(vol / 1_000_000).toFixed(2)}M`;
  if (abs >= 1_000) return `${(vol / 1_000).toFixed(1)}K`;
  return vol.toLocaleString();
}

type SessionKind = "Intraday" | "Pre" | "Post" | "Overnight";

function normalizeSessionKind(raw?: string): SessionKind {
  const low = (raw ?? "").trim().toLowerCase();
  if (low === "pre" || low === "pre_market" || low === "premarket") return "Pre";
  if (low === "post" || low === "post_market" || low === "postmarket") return "Post";
  if (low === "overnight" || low === "night") return "Overnight";
  return "Intraday";
}

const SESSION_META: Record<
  SessionKind,
  { label: string; bg: string; badgeClass: string }
> = {
  Intraday: {
    label: "常规",
    bg: "transparent",
    badgeClass: "bg-slate-800/80 text-slate-300 border-slate-700/70",
  },
  Pre: {
    label: "盘前",
    bg: "rgba(245, 158, 11, 0.085)",
    badgeClass: "bg-amber-500/15 text-amber-300 border-amber-500/35",
  },
  Post: {
    label: "盘后",
    bg: "rgba(56, 189, 248, 0.085)",
    badgeClass: "bg-sky-500/15 text-sky-300 border-sky-500/35",
  },
  Overnight: {
    label: "夜盘",
    bg: "rgba(139, 92, 246, 0.115)",
    badgeClass: "bg-violet-500/15 text-violet-300 border-violet-500/35",
  },
};

export function KlineChart({
  symbol,
  symbolName,
  period,
  timezone,
  bars,
  fills = EMPTY_FILLS,
  indicators = EMPTY_INDICATORS,
  focusTime = null,
  height = 460,
  showVolume = true,
  onSelectDateRange,
}: KlineChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const lastContextKeyRef = useRef<string | null>(null);
  const lastBarCountRef = useRef<number>(0);
  const savedRangeRef = useRef<LogicalRange | null>(null);
  const [showMarkers, setShowMarkers] = useState(true);
  const [showIndicators, setShowIndicators] = useState(true);
  const [showSessionBands, setShowSessionBands] = useState(true);
  const [hiddenSeries, setHiddenSeries] = useState<Set<string>>(() => new Set());
  const [hoverState, setHoverState] = useState<HoverState | null>(null);

  // Interactive K-line box date-range selection state
  const [brushMode, setBrushMode] = useState(false);
  const [draftBox, setDraftBox] = useState<{ startIdx: number; endIdx: number } | null>(null);
  const [isDraggingBox, setIsDraggingBox] = useState(false);
  const [rangeRenderTick, setRangeRenderTick] = useState(0);
  const dragActionRef = useRef<
    | { kind: "new"; anchorIdx: number }
    | { kind: "resize-left"; fixedEndIdx: number }
    | { kind: "resize-right"; fixedStartIdx: number }
    | null
  >(null);

  const firstBarTime = bars.length > 0 ? bars[0].time : "";
  const contextKey = `${symbol}|${period}|${firstBarTime}`;

  const toggleSeries = (name: string) => {
    setHiddenSeries((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  };

  const barMap = useMemo(() => {
    const map = new Map<number, BarPoint>();
    for (const b of bars) map.set(b.time, b);
    return map;
  }, [bars]);

  // Precompute contiguous non-RTH (Pre / Post / Overnight) bar index runs for 23/5 visual shading
  const sessionSegments = useMemo(() => {
    const segs: { kind: Exclude<SessionKind, "Intraday">; startIdx: number; endIdx: number }[] = [];
    for (let i = 0; i < bars.length; i++) {
      const kind = normalizeSessionKind(bars[i].session);
      if (kind === "Intraday") continue;
      const prev = segs[segs.length - 1];
      if (prev && prev.kind === kind && prev.endIdx === i - 1) {
        prev.endIdx = i;
      } else {
        segs.push({ kind, startIdx: i, endIdx: i });
      }
    }
    return segs;
  }, [bars]);

  const hasExtendedSessions = sessionSegments.length > 0;

  // O(1) lookup of any indicator's value at any bar timestamp (plus fallback latest value)
  const { indicatorValueMap, indicatorLatestMap } = useMemo(() => {
    const valMap = new Map<string, Map<number, number>>();
    const latestMap = new Map<string, number>();
    for (const [name, data] of Object.entries(indicators)) {
      if (!data.points.length) continue;
      const pts = new Map<number, number>();
      for (const p of data.points) pts.set(p.time, p.value);
      valMap.set(name, pts);
      latestMap.set(name, data.points[data.points.length - 1].value);
    }
    return { indicatorValueMap: valMap, indicatorLatestMap: latestMap };
  }, [indicators]);

  const indicatorEntries = useMemo(() => Object.entries(indicators), [indicators]);

  const mainIndicators = useMemo(
    () => indicatorEntries.filter(([, v]) => v.pane === "main" && v.points.length > 0),
    [indicatorEntries]
  );

  const volumeIndicators = useMemo(
    () => indicatorEntries.filter(([, v]) => v.pane === "volume" && v.points.length > 0),
    [indicatorEntries]
  );

  const subGroups = useMemo(() => {
    const map = new Map<string, [string, IndicatorSeriesData][]>();
    for (const entry of indicatorEntries) {
      const [name, data] = entry;
      if (data.pane !== "sub" || data.points.length === 0) continue;
      const g = inferSubGroup(name, data.group);
      const list = map.get(g) ?? [];
      list.push(entry);
      map.set(g, list);
    }
    return Array.from(map.entries());
  }, [indicatorEntries]);

  // Consistent color map for every indicator (shared by chart series, legend chips, and crosshair HUD)
  const colorMap = useMemo(() => {
    const map = new Map<string, string>();
    mainIndicators.forEach(([name, data], idx) => {
      const defaultColor = name.toLowerCase().startsWith("stop_")
        ? "#fb7185"
        : OVERLAY_COLORS[idx % OVERLAY_COLORS.length];
      map.set(name, data.color || defaultColor);
    });
    volumeIndicators.forEach(([name, data], idx) => {
      map.set(name, data.color || OVERLAY_COLORS[(idx + 1) % OVERLAY_COLORS.length]);
    });
    subGroups.forEach(([, entries]) => {
      entries.forEach(([name, data], idx) => {
        map.set(name, data.color || SUB_COLORS[idx % SUB_COLORS.length]);
      });
    });
    return map;
  }, [mainIndicators, volumeIndicators, subGroups]);

  const effectiveShowVolume = showVolume && !hiddenSeries.has(VOL_SERIES_KEY);

  const visibleMainIndicators = useMemo(
    () => (showIndicators ? mainIndicators.filter(([name]) => !hiddenSeries.has(name)) : []),
    [showIndicators, mainIndicators, hiddenSeries]
  );

  const visibleVolumeIndicators = useMemo(
    () =>
      showIndicators && effectiveShowVolume
        ? volumeIndicators.filter(([name]) => !hiddenSeries.has(name))
        : [],
    [showIndicators, effectiveShowVolume, volumeIndicators, hiddenSeries]
  );

  const visibleSubGroups = useMemo(() => {
    if (!showIndicators) return [];
    const out: [string, [string, IndicatorSeriesData][]][] = [];
    for (const [group, entries] of subGroups) {
      const vis = entries.filter(([name]) => !hiddenSeries.has(name));
      if (vis.length > 0) out.push([group, vis]);
    }
    return out;
  }, [showIndicators, subGroups, hiddenSeries]);

  const visibleIndicatorCount =
    visibleMainIndicators.length +
    visibleVolumeIndicators.length +
    visibleSubGroups.reduce((sum, [, e]) => sum + e.length, 0);

  const activeBar = hoverState?.bar ?? (bars.length > 0 ? bars[bars.length - 1] : null);
  const hoverTime = hoverState?.bar.time ?? null;

  const getDisplayIndicatorVal = (name: string): number | undefined => {
    if (hoverTime !== null) {
      return indicatorValueMap.get(name)?.get(hoverTime);
    }
    return indicatorLatestMap.get(name);
  };

  useEffect(() => {
    const el = containerRef.current;
    if (!el || bars.length === 0) return;

    const volPaneIndex = effectiveShowVolume ? 1 : -1;
    const subPaneStartIndex = effectiveShowVolume ? 2 : 1;
    const extraSubHeight = visibleSubGroups.length * 108;
    const totalHeight = Math.max(height, 360) + (effectiveShowVolume ? 88 : 0) + extraSubHeight;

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
        tickMarkFormatter: (time: Time, tickMarkType: TickMarkType) =>
          formatAxisTickMark(time, tickMarkType),
      },
      localization: {
        timeFormatter: (t: Time) => {
          if (typeof t === "number") return formatBarTime(t, period);
          return String(t);
        },
      },
    });
    chartRef.current = chart;

    // Pane 0: Candlestick (CN convention: Red Up / Green Down)
    const candleSeries = chart.addSeries(
      CandlestickSeries,
      {
        upColor: MARKET_UP_HEX,
        downColor: MARKET_DOWN_HEX,
        borderVisible: false,
        wickUpColor: MARKET_UP_HEX,
        wickDownColor: MARKET_DOWN_HEX,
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

    // Main overlays on Pane 0 (hide static right-axis clutter; live crosshair values show in legend + tooltip!)
    visibleMainIndicators.forEach(([name, data]) => {
      const lowerName = name.toLowerCase();
      const isStopLine = lowerName.startsWith("stop_");
      const isBandEdge =
        isStopLine ||
        lowerName.includes("upper") ||
        lowerName.includes("lower") ||
        lowerName.startsWith("orb_") ||
        lowerName.startsWith("dc_");
      const color = colorMap.get(name) ?? "#38bdf8";
      const line = chart.addSeries(
        LineSeries,
        {
          color,
          lineWidth: isStopLine ? 2 : isBandEdge ? 1 : 2,
          lineStyle: isBandEdge ? LineStyle.Dashed : LineStyle.Solid,
          priceLineVisible: false,
          lastValueVisible: false,
          crosshairMarkerVisible: true,
          crosshairMarkerRadius: 3,
          title: "",
        },
        0
      );
      if (isStopLine && bars.length > 0) {
        const byTime = new Map<number, number>();
        for (const p of data.points) byTime.set(p.time, p.value);
        line.setData(
          bars.map((b) => {
            const v = byTime.get(b.time);
            return v !== undefined
              ? { time: b.time as UTCTimestamp, value: v }
              : { time: b.time as UTCTimestamp };
          })
        );
      } else {
        line.setData(
          data.points.map((p) => ({
            time: p.time as UTCTimestamp,
            value: p.value,
          }))
        );
      }
    });

    // Trade execution markers on Pane 0
    if (showMarkers && fills.length > 0) {
      const sortedFills = fills.toSorted((a, b) => a.time - b.time);
      const markers: SeriesMarker<Time>[] = sortedFills.map((f) => ({
        time: f.time as UTCTimestamp,
        position: f.side === "BUY" ? "belowBar" : "aboveBar",
        color: marketSideHex(f.side),
        shape: f.side === "BUY" ? "arrowUp" : "arrowDown",
        text: `${f.side === "BUY" ? "B" : "S"} @${f.price.toFixed(2)}`,
      }));
      createSeriesMarkers(candleSeries, markers);
    }

    // Pane 1 (optional): Volume Histogram + Volume MAs
    if (effectiveShowVolume && volPaneIndex >= 0) {
      const volumeSeries = chart.addSeries(
        HistogramSeries,
        {
          priceFormat: { type: "volume" },
          priceLineVisible: false,
          lastValueVisible: false,
        },
        volPaneIndex
      );
      volumeSeries.setData(
        bars.map((b) => ({
          time: b.time as UTCTimestamp,
          value: b.volume,
          color: b.close >= b.open ? MARKET_UP_VOLUME_RGBA : MARKET_DOWN_VOLUME_RGBA,
        }))
      );

      visibleVolumeIndicators.forEach(([name, data]) => {
        const line = chart.addSeries(
          LineSeries,
          {
            color: colorMap.get(name) ?? "#f59e0b",
            lineWidth: 1,
            priceFormat: { type: "volume" },
            priceLineVisible: false,
            lastValueVisible: false,
            title: "",
          },
          volPaneIndex
        );
        line.setData(
          data.points.map((p) => ({
            time: p.time as UTCTimestamp,
            value: p.value,
          }))
        );
      });
    }

    // Pane 2+: Independent Sub-panes per Oscillator Group
    visibleSubGroups.forEach(([group, entries], groupIdx) => {
      const paneIdx = subPaneStartIndex + groupIdx;
      let priceLinesAttached = false;

      entries.forEach(([name, data]) => {
        if (data.series_type === "histogram") {
          const hist = chart.addSeries(
            HistogramSeries,
            {
              priceLineVisible: false,
              lastValueVisible: false,
              title: "",
            },
            paneIdx
          );
          hist.setData(
            data.points.map((p) => ({
              time: p.time as UTCTimestamp,
              value: p.value,
              color: p.value >= 0 ? MARKET_UP_HIST_RGBA : MARKET_DOWN_HIST_RGBA,
            }))
          );
          if (!priceLinesAttached && group === "macd") {
            priceLinesAttached = true;
            hist.createPriceLine({
              price: 0,
              color: "rgba(148, 163, 184, 0.35)",
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: true,
              title: "0",
            });
          }
          return;
        }

        const subLine = chart.addSeries(
          LineSeries,
          {
            color: colorMap.get(name) ?? "#c084fc",
            lineWidth: 2,
            priceLineVisible: false,
            lastValueVisible: false,
            title: "",
          },
          paneIdx
        );
        subLine.setData(
          data.points.map((p) => ({
            time: p.time as UTCTimestamp,
            value: p.value,
          }))
        );

        if (!priceLinesAttached) {
          if (group === "rsi") {
            priceLinesAttached = true;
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
          } else if (group === "mfi" || group === "kdj") {
            priceLinesAttached = true;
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
          } else if (group === "cmf" || group === "macd") {
            priceLinesAttached = true;
            subLine.createPriceLine({
              price: 0,
              color: "rgba(148, 163, 184, 0.4)",
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: true,
              title: "0",
            });
          } else if (group === "rvol") {
            priceLinesAttached = true;
            subLine.createPriceLine({
              price: 1.5,
              color: "rgba(245, 158, 11, 0.45)",
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: true,
              title: "1.5x",
            });
            subLine.createPriceLine({
              price: 1.0,
              color: "rgba(148, 163, 184, 0.35)",
              lineWidth: 1,
              lineStyle: LineStyle.Dotted,
              axisLabelVisible: true,
              title: "1.0x",
            });
          }
        }
      });
    });

    // Configure pane heights proportionally
    const panes = chart.panes();
    if (effectiveShowVolume && panes.length >= 2) {
      panes[1].setHeight(88);
    }
    for (let i = subPaneStartIndex; i < panes.length; i++) {
      panes[i].setHeight(106);
    }

    const isSameContext = lastContextKeyRef.current === contextKey;
    const prevBarCount = lastBarCountRef.current;
    lastContextKeyRef.current = contextKey;
    lastBarCountRef.current = bars.length;
    if (isSameContext && savedRangeRef.current) {
      const delta = bars.length - prevBarCount;
      const wasAtRightEdge = prevBarCount > 0 && savedRangeRef.current.to >= prevBarCount - 2;
      if (delta > 0 && wasAtRightEdge) {
        chart.timeScale().setVisibleLogicalRange({
          from: savedRangeRef.current.from + delta,
          to: savedRangeRef.current.to + delta,
        });
      } else {
        chart.timeScale().setVisibleLogicalRange(savedRangeRef.current);
      }
    } else {
      savedRangeRef.current = null;
      if (bars.length > 265) {
        chart.timeScale().setVisibleLogicalRange({
          from: bars.length - 252,
          to: bars.length + 6,
        });
      } else {
        chart.timeScale().fitContent();
      }
    }

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || typeof param.time !== "number" || !param.point) {
        setHoverState((prev) => (prev === null ? prev : null));
        return;
      }
      const found = barMap.get(param.time) ?? null;
      if (!found) {
        setHoverState((prev) => (prev === null ? prev : null));
        return;
      }
      const x = param.point.x;
      const y = param.point.y;
      if (x < 0 || y < 0 || x > el.clientWidth || y > totalHeight) {
        setHoverState((prev) => (prev === null ? prev : null));
        return;
      }
      setHoverState({
        bar: found,
        x,
        y,
        chartW: el.clientWidth,
        chartH: totalHeight,
      });
    });

    const onRangeChange = () => {
      setRangeRenderTick((t) => t + 1);
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(onRangeChange);

    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.width > 0) {
          chart.applyOptions({ width: entry.contentRect.width });
          setRangeRenderTick((t) => t + 1);
        }
      }
    });
    observer.observe(el);

    return () => {
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onRangeChange);
      const currentRange = chart.timeScale().getVisibleLogicalRange();
      if (currentRange) {
        savedRangeRef.current = currentRange;
      }
      observer.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [
    contextKey,
    bars,
    fills,
    visibleMainIndicators,
    visibleVolumeIndicators,
    visibleSubGroups,
    effectiveShowVolume,
    showMarkers,
    timezone,
    height,
    barMap,
    colorMap,
  ]);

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

  // Reset any drawn selection box when switching symbol/period context
  useEffect(() => {
    setDraftBox(null);
    setIsDraggingBox(false);
    dragActionRef.current = null;
  }, [contextKey]);

  const xToBarIndex = useCallback(
    (clientX: number): number | null => {
      const el = containerRef.current;
      const chart = chartRef.current;
      if (!el || !chart || bars.length === 0) return null;
      const rect = el.getBoundingClientRect();
      const localX = Math.max(0, Math.min(rect.width, clientX - rect.left));
      const logical = chart.timeScale().coordinateToLogical(localX);
      if (logical === null || !Number.isFinite(logical)) return null;
      return Math.max(0, Math.min(bars.length - 1, Math.round(logical)));
    },
    [bars.length]
  );

  const confirmDraftBox = useCallback(() => {
    if (!draftBox || !onSelectDateRange || bars.length === 0) return;
    const sIdx = Math.max(0, Math.min(bars.length - 1, Math.min(draftBox.startIdx, draftBox.endIdx)));
    const eIdx = Math.max(0, Math.min(bars.length - 1, Math.max(draftBox.startIdx, draftBox.endIdx)));
    const startIso = formatInTimeZone(bars[sIdx].time, DISPLAY_TIMEZONE, "YYYY-MM-DD");
    const endIso = formatInTimeZone(bars[eIdx].time, DISPLAY_TIMEZONE, "YYYY-MM-DD");
    setDraftBox(null);
    setBrushMode(false);
    setIsDraggingBox(false);
    dragActionRef.current = null;
    onSelectDateRange(startIso, endIso);
  }, [draftBox, onSelectDateRange, bars, timezone]);

  const cancelDraftBox = useCallback(() => {
    setDraftBox(null);
    setBrushMode(false);
    setIsDraggingBox(false);
    dragActionRef.current = null;
  }, []);

  // Global mousemove / mouseup while dragging or resizing the selection box
  useEffect(() => {
    if (!isDraggingBox) return;
    const onMouseMove = (e: MouseEvent) => {
      const act = dragActionRef.current;
      if (!act) return;
      const idx = xToBarIndex(e.clientX);
      if (idx === null) return;
      if (act.kind === "new") {
        setDraftBox({
          startIdx: Math.min(act.anchorIdx, idx),
          endIdx: Math.max(act.anchorIdx, idx),
        });
      } else if (act.kind === "resize-left") {
        setDraftBox({
          startIdx: Math.min(idx, act.fixedEndIdx),
          endIdx: Math.max(idx, act.fixedEndIdx),
        });
      } else if (act.kind === "resize-right") {
        setDraftBox({
          startIdx: Math.min(act.fixedStartIdx, idx),
          endIdx: Math.max(act.fixedStartIdx, idx),
        });
      }
    };
    const onMouseUp = () => {
      dragActionRef.current = null;
      setIsDraggingBox(false);
    };
    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, [isDraggingBox, xToBarIndex]);

  // Keyboard shortcuts when brush mode or box is active (Esc cancels, Enter applies)
  useEffect(() => {
    if (!brushMode && !draftBox) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        cancelDraftBox();
      } else if (e.key === "Enter" && draftBox && !isDraggingBox) {
        e.preventDefault();
        confirmDraftBox();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [brushMode, draftBox, isDraggingBox, cancelDraftBox, confirmDraftBox]);

  const sessionBands = useMemo(() => {
    void rangeRenderTick;
    if (!showSessionBands || !hasExtendedSessions || !chartRef.current || !containerRef.current || bars.length === 0) {
      return [];
    }
    const ts = chartRef.current.timeScale();
    const vis = ts.getVisibleLogicalRange();
    if (!vis) return [];
    // Leave right price axis clear (~64px)
    const plotW = Math.max(0, (containerRef.current.clientWidth || 0) - 64);
    if (plotW <= 0) return [];
    const visBars = Math.max(1, vis.to - vis.from);
    const halfStep = Math.max(1, (plotW / visBars) * 0.5);

    const bands: { key: string; left: number; width: number; bg: string }[] = [];
    for (const seg of sessionSegments) {
      if (seg.endIdx < vis.from - 2 || seg.startIdx > vis.to + 2) continue;
      const rawL = ts.logicalToCoordinate(seg.startIdx as Logical);
      const rawR = ts.logicalToCoordinate(seg.endIdx as Logical);
      const xL = rawL === null ? (seg.startIdx < vis.from ? 0 : plotW) : rawL - halfStep;
      const xR = rawR === null ? (seg.endIdx > vis.to ? plotW : 0) : rawR + halfStep;
      const left = Math.max(0, Math.min(plotW, Math.min(xL, xR)));
      const right = Math.max(0, Math.min(plotW, Math.max(xL, xR)));
      const width = right - left;
      if (width < 1) continue;
      bands.push({
        key: `${seg.kind}-${seg.startIdx}`,
        left,
        width,
        bg: SESSION_META[seg.kind].bg,
      });
    }
    return bands;
  }, [showSessionBands, hasExtendedSessions, sessionSegments, bars.length, rangeRenderTick]);

  const draftBoxInfo = useMemo(() => {
    void rangeRenderTick;
    if (!draftBox || !chartRef.current || !containerRef.current || bars.length === 0) return null;
    const sIdx = Math.max(0, Math.min(bars.length - 1, Math.min(draftBox.startIdx, draftBox.endIdx)));
    const eIdx = Math.max(0, Math.min(bars.length - 1, Math.max(draftBox.startIdx, draftBox.endIdx)));
    const ts = chartRef.current.timeScale();
    const chartW = containerRef.current.clientWidth || 1;
    const rawL = ts.logicalToCoordinate(sIdx as Logical);
    const rawR = ts.logicalToCoordinate(eIdx as Logical);
    const leftPx = rawL === null ? 0 : Math.max(0, Math.min(chartW, rawL));
    const rightPx = rawR === null ? chartW : Math.max(0, Math.min(chartW, rawR));
    const x1 = Math.min(leftPx, rightPx);
    const x2 = Math.max(leftPx, rightPx);
    const widthPx = Math.max(4, x2 - x1);
    const startBar = bars[sIdx];
    const endBar = bars[eIdx];
    const startIso = formatInTimeZone(startBar.time, DISPLAY_TIMEZONE, "YYYY-MM-DD");
    const endIso = formatInTimeZone(endBar.time, DISPLAY_TIMEZONE, "YYYY-MM-DD");
    const spanReturnPct =
      startBar.open > 0 ? ((endBar.close - startBar.open) / startBar.open) * 100 : 0;
    const barCount = eIdx - sIdx + 1;
    const centerX = Math.max(150, Math.min(chartW - 150, x1 + widthPx / 2));
    return {
      sIdx,
      eIdx,
      x1,
      x2,
      widthPx,
      centerX,
      startIso,
      endIso,
      barCount,
      spanReturnPct,
    };
  }, [draftBox, bars, timezone, rangeRenderTick]);

  const startNewBoxAt = useCallback(
    (clientX: number) => {
      const idx = xToBarIndex(clientX);
      if (idx === null) return;
      dragActionRef.current = { kind: "new", anchorIdx: idx };
      setDraftBox({ startIdx: idx, endIdx: idx });
      setIsDraggingBox(true);
      setHoverState(null);
    },
    [xToBarIndex]
  );

  const changePct =
    activeBar && activeBar.open > 0
      ? ((activeBar.close - activeBar.open) / activeBar.open) * 100
      : 0;

  const hasLegendItems =
    showVolume || mainIndicators.length > 0 || volumeIndicators.length > 0 || subGroups.length > 0;

  // Floating crosshair tooltip data (visible indicators at the hovered vertical line)
  const tooltipIndicators = useMemo(() => {
    if (!hoverState) return [];
    const list: { name: string; label: string; color: string; value: number }[] = [];
    for (const [name] of visibleMainIndicators) {
      const val = indicatorValueMap.get(name)?.get(hoverState.bar.time);
      if (val !== undefined) {
        list.push({
          name,
          label: name.toUpperCase(),
          color: colorMap.get(name) ?? "#38bdf8",
          value: val,
        });
      }
    }
    for (const [name] of visibleVolumeIndicators) {
      const val = indicatorValueMap.get(name)?.get(hoverState.bar.time);
      if (val !== undefined) {
        list.push({
          name,
          label: name.toUpperCase(),
          color: colorMap.get(name) ?? "#f59e0b",
          value: val,
        });
      }
    }
    for (const [, entries] of visibleSubGroups) {
      for (const [name] of entries) {
        const val = indicatorValueMap.get(name)?.get(hoverState.bar.time);
        if (val !== undefined) {
          list.push({
            name,
            label: name.toUpperCase(),
            color: colorMap.get(name) ?? "#c084fc",
            value: val,
          });
        }
      }
    }
    return list;
  }, [
    hoverState,
    visibleMainIndicators,
    visibleVolumeIndicators,
    visibleSubGroups,
    indicatorValueMap,
    colorMap,
  ]);

  // Smart left/right positioning for crosshair tooltip so it never covers the hovered candle
  const tooltipStyle = useMemo(() => {
    if (!hoverState) return null;
    const tipWidth = 212;
    const estHeight = 112 + tooltipIndicators.length * 18;
    const placeLeft = hoverState.x > hoverState.chartW * 0.58;
    const left = placeLeft
      ? Math.max(10, hoverState.x - tipWidth - 18)
      : Math.min(hoverState.chartW - tipWidth - 76, hoverState.x + 18);
    const top = Math.max(10, Math.min(hoverState.y - 24, hoverState.chartH - estHeight - 12));
    return { left, top, width: tipWidth };
  }, [hoverState, tooltipIndicators.length]);

  return (
    <div className="relative flex flex-col rounded-xl border border-slate-800/80 bg-[#0b1120] overflow-hidden">
      {/* Top Legend & Controls HUD — strictly single-line flex-nowrap so hover digit width never shifts chart height */}
      <div className="flex items-center justify-between gap-2 px-3 h-11 border-b border-slate-800/70 bg-slate-900/50">
        <div className="flex items-center gap-x-2.5 min-w-0 flex-1 overflow-x-auto whitespace-nowrap text-xs">
          <div className="flex items-center gap-1.5 shrink-0">
            {symbolName ? (
              <>
                <span className="font-semibold text-slate-100">{symbolName}</span>
                <span className="text-slate-400 tracking-wide font-mono-num">{symbol}</span>
              </>
            ) : (
              <span className="font-semibold text-slate-100 tracking-wide font-mono-num">{symbol}</span>
            )}
            <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 font-mono-num text-[11px]">
              {period}
            </span>
            <span
              title="所有行情与图表统一按北京时间 (UTC+8) 展示"
              className="text-slate-500 text-[11px] hidden 2xl:inline"
            >
              {DISPLAY_TIMEZONE_LABEL}
            </span>
          </div>

          {activeBar && (
            <div className="flex items-center gap-x-2 font-mono-num text-[11px] shrink-0 pr-1">
              <span className="text-slate-400">{formatBarTime(activeBar.time, period)}</span>
              {hasExtendedSessions && (
                <span
                  className={`px-1.5 py-0.5 rounded border text-[10px] leading-none font-sans ${
                    SESSION_META[normalizeSessionKind(activeBar.session)].badgeClass
                  }`}
                >
                  {SESSION_META[normalizeSessionKind(activeBar.session)].label}
                </span>
              )}
              <span className="text-slate-400">
                O <strong className="text-slate-200 font-medium">{activeBar.open.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                H <strong className={`${MARKET_UP_TEXT} font-medium`}>{activeBar.high.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                L <strong className={`${MARKET_DOWN_TEXT} font-medium`}>{activeBar.low.toFixed(3)}</strong>
              </span>
              <span className="text-slate-400">
                C{" "}
                <strong className={`${marketTextClass(changePct)} font-medium`}>
                  {activeBar.close.toFixed(3)} ({changePct >= 0 ? "+" : ""}
                  {changePct.toFixed(2)}%)
                </strong>
              </span>
              <span className="text-slate-400" title={`成交量: ${activeBar.volume.toLocaleString()}`}>
                V <strong className="text-slate-300 font-medium">{formatCompactVolume(activeBar.volume)}</strong>
              </span>
            </div>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {hasExtendedSessions && (
            <button
              type="button"
              onClick={() => setShowSessionBands((v) => !v)}
              className={`inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-medium border transition cursor-pointer ${
                showSessionBands
                  ? "bg-violet-500/15 text-violet-300 border-violet-500/35"
                  : "bg-slate-800/70 text-slate-400 border-slate-700/60 hover:text-slate-200"
              }`}
              title="显示/隐藏盘前(琥珀)、盘后(天蓝)、夜盘(紫)时段底纹"
            >
              时段底纹
            </button>
          )}
          {indicatorEntries.length > 0 && (
            <button
              type="button"
              onClick={() => {
                if (!showIndicators) {
                  setShowIndicators(true);
                } else if (visibleIndicatorCount === 0) {
                  setHiddenSeries(new Set());
                } else {
                  setShowIndicators(false);
                }
              }}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-medium border transition cursor-pointer ${
                showIndicators && visibleIndicatorCount > 0
                  ? "bg-cyan-500/15 text-cyan-300 border-cyan-500/30"
                  : "bg-slate-800/70 text-slate-400 border-slate-700/60 hover:text-slate-200"
              }`}
              title="一键显示/隐藏全部指标"
            >
              {showIndicators && visibleIndicatorCount > 0 ? (
                <Eye className="w-3 h-3" />
              ) : (
                <EyeOff className="w-3 h-3" />
              )}
              指标 ({visibleIndicatorCount}/{indicatorEntries.length})
            </button>
          )}
          {fills.length > 0 && (
            <button
              type="button"
              onClick={() => setShowMarkers((v) => !v)}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-medium border transition cursor-pointer ${
                showMarkers
                  ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                  : "bg-slate-800/70 text-slate-400 border-slate-700/60 hover:text-slate-200"
              }`}
            >
              买卖点 ({fills.length})
            </button>
          )}
          {onSelectDateRange && bars.length > 1 && (
            <button
              type="button"
              onClick={() => {
                if (brushMode || draftBox) {
                  cancelDraftBox();
                } else {
                  setBrushMode(true);
                }
              }}
              className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[11px] font-medium border transition cursor-pointer ${
                brushMode || draftBox
                  ? "bg-cyan-500/20 text-cyan-200 border-cyan-400/60 ring-1 ring-cyan-400/25"
                  : "bg-slate-800/70 text-slate-300 border-slate-700/60 hover:text-cyan-200 hover:border-cyan-500/40"
              }`}
              title="在 K 线图上按住拖拽框选起止日期（也可随时按住 Shift + 拖拽）"
            >
              <BoxSelect className="w-3 h-3" />
              {brushMode || draftBox ? "退出框选" : "框选区间"}
            </button>
          )}
          <button
            type="button"
            onClick={() => chartRef.current?.timeScale().fitContent()}
            className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] bg-slate-800/70 text-slate-300 border border-slate-700/60 hover:bg-slate-700/70 transition cursor-pointer"
            title="自适应全部区间"
          >
            <Maximize2 className="w-3 h-3" />
            全览
          </button>
        </div>
      </div>

      {/* Interactive Indicator Legend Bar: click each pill to toggle individually, live crosshair value, `?` help */}
      {hasLegendItems && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5 px-4 py-1.5 bg-[#0b1120] border-b border-slate-800/40 text-[11px] font-mono-num">
          {mainIndicators.map(([name]) => {
            const isHidden = !showIndicators || hiddenSeries.has(name);
            const color = colorMap.get(name) ?? "#38bdf8";
            const liveVal = getDisplayIndicatorVal(name);
            return (
              <span
                key={name}
                className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 transition ${
                  isHidden
                    ? "opacity-45 text-slate-500 bg-slate-900/50"
                    : "text-slate-200 hover:bg-slate-800/70"
                }`}
              >
                <button
                  type="button"
                  onClick={() => {
                    if (!showIndicators) {
                      setShowIndicators(true);
                      setHiddenSeries((prev) => {
                        const next = new Set(prev);
                        next.delete(name);
                        return next;
                      });
                    } else {
                      toggleSeries(name);
                    }
                  }}
                  title={isHidden ? `点击显示 ${name.toUpperCase()}` : `点击隐藏 ${name.toUpperCase()}`}
                  className="inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <span
                    className="w-2.5 h-0.5 rounded-full shrink-0"
                    style={{ backgroundColor: isHidden ? "#475569" : color }}
                  />
                  <span className={isHidden ? "line-through" : ""}>{name.toUpperCase()}</span>
                  {!isHidden && liveVal !== undefined && (
                    <span className="font-semibold" style={{ color }}>
                      {formatIndicatorVal(name, liveVal)}
                    </span>
                  )}
                </button>
                <HelpPopover entry={getIndicatorHelp(name)} />
              </span>
            );
          })}

          {showVolume && (
            <span
              className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 transition ${
                !effectiveShowVolume
                  ? "opacity-45 text-slate-500 bg-slate-900/50"
                  : "text-slate-300 hover:bg-slate-800/70"
              }`}
            >
              <button
                type="button"
                onClick={() => toggleSeries(VOL_SERIES_KEY)}
                title={effectiveShowVolume ? "点击隐藏成交量副图" : "点击显示成交量副图"}
                className="inline-flex items-center gap-1.5 cursor-pointer"
              >
                <span
                  className={`w-2.5 h-2 rounded-[2px] shrink-0 ${
                    effectiveShowVolume ? "bg-emerald-400/65" : "bg-slate-600"
                  }`}
                />
                <span className={!effectiveShowVolume ? "line-through" : ""}>[成交量] VOL</span>
                {effectiveShowVolume && activeBar && (
                  <span
                    className="text-slate-200 font-semibold inline-block min-w-[6ch] text-right"
                    title={activeBar.volume.toLocaleString()}
                  >
                    {formatCompactVolume(activeBar.volume)}
                  </span>
                )}
              </button>
              <HelpPopover entry={getIndicatorHelp("vol")} />
            </span>
          )}

          {volumeIndicators.map(([name]) => {
            const isHidden = !showIndicators || !effectiveShowVolume || hiddenSeries.has(name);
            const color = colorMap.get(name) ?? "#f59e0b";
            const liveVal = getDisplayIndicatorVal(name);
            return (
              <span
                key={name}
                className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 transition ${
                  isHidden
                    ? "opacity-45 text-slate-500 bg-slate-900/50"
                    : "text-slate-300 hover:bg-slate-800/70"
                }`}
              >
                <button
                  type="button"
                  onClick={() => toggleSeries(name)}
                  title={isHidden ? `点击显示 ${name.toUpperCase()}` : `点击隐藏 ${name.toUpperCase()}`}
                  className="inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <span
                    className="w-2.5 h-0.5 rounded-full shrink-0"
                    style={{ backgroundColor: isHidden ? "#475569" : color }}
                  />
                  <span className={isHidden ? "line-through" : ""}>{name.toUpperCase()}</span>
                  {!isHidden && liveVal !== undefined && (
                    <span className="font-semibold" style={{ color }}>
                      {formatIndicatorVal(name, liveVal)}
                    </span>
                  )}
                </button>
                <HelpPopover entry={getIndicatorHelp(name)} />
              </span>
            );
          })}

          {subGroups.map(([group, entries]) =>
            entries.map(([name, data]) => {
              const isHidden = !showIndicators || hiddenSeries.has(name);
              const color = colorMap.get(name) ?? "#c084fc";
              const liveVal = getDisplayIndicatorVal(name);
              return (
                <span
                  key={name}
                  className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 transition ${
                    isHidden
                      ? "opacity-45 text-slate-500 bg-slate-900/50"
                      : "text-slate-300 hover:bg-slate-800/70"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => {
                      if (!showIndicators) {
                        setShowIndicators(true);
                        setHiddenSeries((prev) => {
                          const next = new Set(prev);
                          next.delete(name);
                          return next;
                        });
                      } else {
                        toggleSeries(name);
                      }
                    }}
                    title={isHidden ? `点击显示 ${name.toUpperCase()}` : `点击隐藏 ${name.toUpperCase()}`}
                    className="inline-flex items-center gap-1.5 cursor-pointer"
                  >
                    <span
                      className={
                        data.series_type === "histogram"
                          ? "w-2 h-2 rounded-[2px] shrink-0"
                          : "w-2.5 h-0.5 rounded-full shrink-0"
                      }
                      style={{ backgroundColor: isHidden ? "#475569" : color }}
                    />
                    <span className={isHidden ? "line-through" : ""}>
                      [副图·{subGroupLabel(group)}] {name.toUpperCase()}
                    </span>
                    {!isHidden && liveVal !== undefined && (
                      <span
                        className="font-semibold"
                        style={{
                          color:
                            data.series_type === "histogram"
                              ? marketValueColorHex(liveVal)
                              : color,
                        }}
                      >
                        {formatIndicatorVal(name, liveVal)}
                      </span>
                    )}
                  </button>
                  <HelpPopover entry={getIndicatorHelp(name)} />
                </span>
              );
            })
          )}
        </div>
      )}

      {bars.length === 0 ? (
        <div className="flex items-center justify-center h-[360px] text-sm text-slate-500">
          暂无 K 线数据
        </div>
      ) : (
        <div
          className="relative w-full select-none"
          onMouseDownCapture={(e) => {
            if (e.shiftKey && e.button === 0 && onSelectDateRange && bars.length > 1) {
              e.preventDefault();
              e.stopPropagation();
              setBrushMode(true);
              startNewBoxAt(e.clientX);
            }
          }}
        >
          <div ref={containerRef} className="w-full" />

          {/* US 23/5 Extended-Hours Session Shading Bands (Pre / Post / Overnight) */}
          {sessionBands.length > 0 && (
            <div className="pointer-events-none absolute inset-x-0 top-0 bottom-7 z-10 overflow-hidden">
              {sessionBands.map((band) => (
                <div
                  key={band.key}
                  style={{
                    left: band.left,
                    width: band.width,
                    backgroundColor: band.bg,
                  }}
                  className="absolute top-0 bottom-0"
                />
              ))}
            </div>
          )}

          {/* Interactive Box-Select Layer (active when user clicked "框选区间" or Shift+Drag) */}
          {onSelectDateRange && brushMode && (
            <div
              onMouseDown={(e) => {
                if (e.button !== 0) return;
                e.preventDefault();
                startNewBoxAt(e.clientX);
              }}
              className="absolute inset-0 z-30 cursor-crosshair"
            >
              {!draftBox && (
                <div className="pointer-events-none absolute top-3 left-1/2 -translate-x-1/2 rounded-full border border-cyan-400/50 bg-[#071022]/92 backdrop-blur-md px-3.5 py-1 text-[11px] text-cyan-200 shadow-lg shadow-black/50 flex items-center gap-2 whitespace-nowrap">
                  <BoxSelect className="w-3.5 h-3.5 text-cyan-400" />
                  <span>按住左键在 K 线图上拖拽框选起止区间 · Esc 退出</span>
                </div>
              )}
            </div>
          )}

          {/* Drawn Selection Box with Draggable Left/Right Handles + Confirm/Cancel Bar */}
          {onSelectDateRange && draftBoxInfo && (
            <>
              <div
                style={{
                  left: draftBoxInfo.x1,
                  width: draftBoxInfo.widthPx,
                }}
                className="pointer-events-none absolute top-0 bottom-7 z-30 bg-cyan-400/14 border-x-2 border-cyan-400/85"
              />

              {/* Left Edge Resize Handle (Start Date) */}
              <div
                style={{ left: Math.max(0, draftBoxInfo.x1 - 5) }}
                onMouseDown={(e) => {
                  if (e.button !== 0) return;
                  e.preventDefault();
                  e.stopPropagation();
                  dragActionRef.current = { kind: "resize-left", fixedEndIdx: draftBoxInfo.eIdx };
                  setIsDraggingBox(true);
                }}
                title="左右拖拽微调起始日期"
                className="absolute top-0 bottom-7 w-2.5 z-40 cursor-ew-resize group flex items-center justify-center"
              >
                <span className="h-8 w-1 rounded-full bg-cyan-300 shadow shadow-cyan-400/60 group-hover:scale-y-125 transition" />
              </div>

              {/* Right Edge Resize Handle (End Date) */}
              <div
                style={{ left: Math.max(0, draftBoxInfo.x2 - 5) }}
                onMouseDown={(e) => {
                  if (e.button !== 0) return;
                  e.preventDefault();
                  e.stopPropagation();
                  dragActionRef.current = { kind: "resize-right", fixedStartIdx: draftBoxInfo.sIdx };
                  setIsDraggingBox(true);
                }}
                title="左右拖拽微调截止日期"
                className="absolute top-0 bottom-7 w-2.5 z-40 cursor-ew-resize group flex items-center justify-center"
              >
                <span className="h-8 w-1 rounded-full bg-cyan-300 shadow shadow-cyan-400/60 group-hover:scale-y-125 transition" />
              </div>

              {/* Floating Selection Summary & Apply/Cancel Toolbar */}
              <div
                style={{ left: draftBoxInfo.centerX }}
                onMouseDown={(e) => e.stopPropagation()}
                className="absolute top-2.5 -translate-x-1/2 z-40 flex items-center gap-2 rounded-lg border border-cyan-400/55 bg-[#071022]/96 backdrop-blur-md px-2.5 py-1.5 shadow-xl shadow-black/70 text-[11px] whitespace-nowrap"
              >
                <span className="font-mono-num text-cyan-200 font-semibold">
                  {draftBoxInfo.startIso} → {draftBoxInfo.endIso}
                </span>
                <span className="text-slate-400 font-mono-num text-[10px]">
                  {draftBoxInfo.barCount} 根
                </span>
                <span
                  className={`font-mono-num font-semibold text-[10px] ${marketTextClass(
                    draftBoxInfo.spanReturnPct
                  )}`}
                >
                  {draftBoxInfo.spanReturnPct >= 0 ? "+" : ""}
                  {draftBoxInfo.spanReturnPct.toFixed(2)}%
                </span>
                {!isDraggingBox && (
                  <>
                    <button
                      type="button"
                      onClick={confirmDraftBox}
                      className="inline-flex items-center gap-1 rounded-md bg-cyan-500 px-2 py-0.5 text-[11px] font-semibold text-slate-950 hover:bg-cyan-400 transition cursor-pointer"
                    >
                      <Check className="w-3 h-3" />
                      设为起止日期
                    </button>
                    <button
                      type="button"
                      onClick={cancelDraftBox}
                      title="取消框选 (Esc)"
                      className="inline-flex items-center justify-center rounded-md border border-slate-700 bg-slate-800/80 p-0.5 text-slate-300 hover:text-slate-100 hover:border-slate-600 transition cursor-pointer"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </>
                )}
              </div>
            </>
          )}

          {/* Floating Crosshair Readout HUD (follows mouse vertical line with exact OHLCV + indicator values) */}
          {hoverState && tooltipStyle && !brushMode && !draftBox && (
            <div
              style={{
                left: tooltipStyle.left,
                top: tooltipStyle.top,
                width: tooltipStyle.width,
              }}
              className="pointer-events-none absolute z-20 rounded-xl border border-slate-700/80 bg-[#080f1e]/92 backdrop-blur-md px-3 py-2 shadow-xl shadow-black/60 text-[11px] font-mono-num space-y-1.5"
            >
              <div className="flex items-center justify-between gap-1.5 border-b border-slate-800/80 pb-1 text-[10px] text-slate-400">
                <span className="inline-flex items-center gap-1.5">
                  <span>{formatBarTime(hoverState.bar.time, period)}</span>
                  {(hasExtendedSessions || normalizeSessionKind(hoverState.bar.session) !== "Intraday") && (
                    <span
                      className={`px-1 py-0.5 rounded border text-[9px] leading-none font-sans ${
                        SESSION_META[normalizeSessionKind(hoverState.bar.session)].badgeClass
                      }`}
                    >
                      {SESSION_META[normalizeSessionKind(hoverState.bar.session)].label}
                    </span>
                  )}
                </span>
                <span className={`${marketTextClass(changePct)} font-semibold`}>
                  {changePct >= 0 ? "+" : ""}
                  {changePct.toFixed(2)}%
                </span>
              </div>

              <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[11px]">
                <div className="flex justify-between">
                  <span className="text-slate-500">开</span>
                  <span className="text-slate-200">{hoverState.bar.open.toFixed(2)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-500">高</span>
                  <span className={MARKET_UP_TEXT}>{hoverState.bar.high.toFixed(2)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-500">低</span>
                  <span className={MARKET_DOWN_TEXT}>{hoverState.bar.low.toFixed(2)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-500">收</span>
                  <span className={`${marketTextClass(changePct)} font-semibold`}>
                    {hoverState.bar.close.toFixed(2)}
                  </span>
                </div>
              </div>

              <div className="flex justify-between text-[10px] text-slate-400">
                <span className="text-slate-500">量</span>
                <span>{hoverState.bar.volume.toLocaleString()}</span>
              </div>

              {tooltipIndicators.length > 0 && (
                <div className="border-t border-slate-800/80 pt-1 space-y-0.5">
                  {tooltipIndicators.map((ind) => (
                    <div key={ind.name} className="flex items-center justify-between gap-2 text-[11px]">
                      <span className="inline-flex items-center gap-1.5 text-slate-300 truncate">
                        <span
                          className="w-2 h-2 rounded-full shrink-0"
                          style={{ backgroundColor: ind.color }}
                        />
                        <span className="truncate">{ind.label}</span>
                      </span>
                      <span className="font-semibold shrink-0" style={{ color: ind.color }}>
                        {formatIndicatorVal(ind.name, ind.value)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
