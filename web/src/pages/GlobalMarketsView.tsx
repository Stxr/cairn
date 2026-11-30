import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useInterval, useKeyPress, useResponsive } from "ahooks";
import {
  AlertTriangle,
  ArrowUpRight,
  CandlestickChart,
  Check,
  ChevronDown,
  ChevronUp,
  Clock,
  Flame,
  Gauge,
  Globe,
  Heart,
  History,
  LineChart,
  Loader2,
  RefreshCw,
  RotateCcw,
  X,
} from "lucide-react";
import { KlineChart } from "../components/charts/KlineChart";
import { MacroHistoryChart } from "../components/charts/MacroHistoryChart";
import { DatePicker } from "../components/ui/DatePicker";
import { HelpPopover } from "../components/ui/HelpPopover";
import { usePersistedRecord } from "../hooks/usePersistedState";
import { api, formatSignedPct, marketBadgeStyle } from "../lib/api";
import { formatDateWithWeekday } from "../lib/date";
import { COMMON_INDICATOR_OPTIONS, getGlobalAssetHelp, getIndicatorHelp } from "../lib/glossary";
import {
  getInitialTabParams,
  readDateParam,
  readEnumParam,
  useTabQuerySync,
} from "../lib/router";
import type {
  BarPoint,
  GlobalKlinePeriod,
  GlobalMarketItem,
  GlobalMarketKlineResponse,
  GlobalMarketSnapshotResponse,
  MacroHistoryResponse,
  Period,
  WorkbenchPreset,
} from "../types/api";

const EMPTY_BARS: BarPoint[] = [];
const FAVORITES_STORAGE_KEY = "cairn.global.favorites.v1";
const GLOBAL_PREFS_STORAGE_KEY = "cairn.global.prefs.v1";

interface GlobalMarketPrefs {
  klinePeriod: GlobalKlinePeriod;
  selectedIndicators: string[];
  activeGroup: string;
  autoRefresh: boolean;
  showMacroDashboard: boolean;
  showMacroEconomy: boolean;
}

const DEFAULT_GLOBAL_PREFS: GlobalMarketPrefs = {
  klinePeriod: "day",
  selectedIndicators: ["ma", "vol", "macd"],
  activeGroup: "all",
  autoRefresh: true,
  showMacroDashboard: true,
  showMacroEconomy: true,
};

const VALID_GLOBAL_PERIODS = new Set<GlobalKlinePeriod>(["day", "1h", "5m", "1m"]);
const VALID_QUICK_INDICATOR_IDS = new Set<string>([
  "ma",
  "ema",
  "boll",
  "vol",
  "macd",
  "rsi",
  "kdj",
]);

function sanitizeGlobalPrefs(raw: unknown): Partial<GlobalMarketPrefs> {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: Partial<GlobalMarketPrefs> = {};
  if (typeof obj.klinePeriod === "string" && VALID_GLOBAL_PERIODS.has(obj.klinePeriod as GlobalKlinePeriod)) {
    out.klinePeriod = obj.klinePeriod as GlobalKlinePeriod;
  }
  if (Array.isArray(obj.selectedIndicators)) {
    out.selectedIndicators = Array.from(
      new Set(
        obj.selectedIndicators.filter(
          (id): id is string => typeof id === "string" && VALID_QUICK_INDICATOR_IDS.has(id)
        )
      )
    );
  }
  if (typeof obj.activeGroup === "string" && obj.activeGroup.trim().length > 0) {
    out.activeGroup = obj.activeGroup;
  }
  if (typeof obj.autoRefresh === "boolean") out.autoRefresh = obj.autoRefresh;
  if (typeof obj.showMacroDashboard === "boolean") out.showMacroDashboard = obj.showMacroDashboard;
  if (typeof obj.showMacroEconomy === "boolean") out.showMacroEconomy = obj.showMacroEconomy;
  return out;
}

function loadFavoriteIds(): string[] {
  try {
    const raw = window.localStorage.getItem(FAVORITES_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.filter((x): x is string => typeof x === "string");
    }
  } catch {
    // ignore storage errors
  }
  return [];
}

function scoreBarColor(score: number): string {
  if (score >= 75) return "bg-rose-400";
  if (score >= 55) return "bg-amber-400";
  if (score >= 35) return "bg-cyan-400";
  return "bg-emerald-400";
}

function gaugeBadgeStyle(id: string): string {
  if (id === "CNN_FNG") return "bg-violet-500/15 text-violet-300 border-violet-500/35";
  if (id === "CRYPTO_FNG") return "bg-amber-500/15 text-amber-300 border-amber-500/35";
  if (id === "GOLD_SILVER_RATIO") return "bg-yellow-500/15 text-yellow-300 border-yellow-500/35";
  if (id === "US_CN_SPREAD") return "bg-sky-500/15 text-sky-300 border-sky-500/35";
  if (id === "US_CPI" || id === "US_PPI") return "bg-rose-500/15 text-rose-300 border-rose-500/35";
  if (id === "CN_CPI" || id === "CN_PPI") return "bg-amber-500/15 text-amber-300 border-amber-500/35";
  if (id === "US_FED_RATE") return "bg-fuchsia-500/15 text-fuchsia-300 border-fuchsia-500/35";
  if (id === "CN_M2") return "bg-cyan-500/15 text-cyan-300 border-cyan-500/35";
  if (id === "CN_PMI" || id === "US_PMI") return "bg-emerald-500/15 text-emerald-300 border-emerald-500/35";
  return "bg-slate-800 text-slate-300 border-slate-700";
}

function macroFallbackTitle(indicatorId: string): string {
  const map: Record<string, string> = {
    TEMP_HK: "港股市场温度 · 历史走势",
    TEMP_US: "美股市场温度 · 历史走势",
    TEMP_CN: "A 股市场温度 · 历史走势",
    CNN_FNG: "CNN 美股恐慌与贪婪 · 历史走势",
    CRYPTO_FNG: "加密市场恐慌与贪婪 · 历史走势",
    GOLD_SILVER_RATIO: "金银比 · 历史走势",
    US_CN_SPREAD: "中美 10 年期国债利差 · 历史走势",
    US_CPI: "美国 CPI 同比 (美元通胀) · 月度历史走势",
    US_PPI: "美国核心 PPI 同比与核心 PPI−CPI 剪刀差 · 月度历史走势",
    CN_CPI: "中国 CPI 同比 · 月度历史走势",
    CN_PPI: "中国 PPI 同比与剪刀差 · 月度历史走势",
    US_FED_RATE: "美联储联邦基金目标利率 · 历史周期",
    CN_M2: "中国 M2 / M1 货币增速 · 月度历史走势",
    CN_PMI: "中国 PMI (制造业 / 非制造业) · 月度历史走势",
    US_PMI: "美国 ISM PMI (制造业 / 服务业) · 月度历史走势",
  };
  return map[indicatorId] ?? "宏观指标历史走势";
}

const GLOBAL_PERIOD_TABS: {
  id: GlobalKlinePeriod;
  label: string;
  hint: string;
  intradayOnly?: boolean;
}[] = [
  { id: "day", label: "日线", hint: "默认历史" },
  { id: "1h", label: "小时线 (1h)", hint: "精细波段" },
  { id: "5m", label: "当日 5m", hint: "日内分钟线", intradayOnly: true },
  { id: "1m", label: "当日 1m", hint: "实时分时", intradayOnly: true },
];

const QUICK_INDICATORS = COMMON_INDICATOR_OPTIONS.filter((o) =>
  ["ma", "ema", "boll", "vol", "macd", "rsi", "kdj"].includes(o.id)
);

function formatPrice(val: number | null, decimals: number, unit?: string): string {
  if (val === null || !Number.isFinite(val)) return "—";
  const formatted = val.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
  return unit === "%" ? `${formatted}%` : formatted;
}

function MiniSparkline({ points, positive }: { points: number[]; positive: boolean }) {
  if (points.length < 2) {
    return <div className="h-8 w-full" />;
  }
  const min = Math.min(...points);
  const max = Math.max(...points);
  const range = max - min || 1;
  const w = 120;
  const h = 30;
  const coords = points.map((v, i) => {
    const x = (i / (points.length - 1)) * w;
    const y = h - 3 - ((v - min) / range) * (h - 6);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const stroke = positive ? "#10b981" : "#f43f5e";
  const fillId = positive ? "spark-up" : "spark-dn";

  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-8 overflow-visible" preserveAspectRatio="none">
      <defs>
        <linearGradient id={fillId} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={stroke} stopOpacity="0.22" />
          <stop offset="100%" stopColor={stroke} stopOpacity="0.0" />
        </linearGradient>
      </defs>
      <polygon points={`0,${h} ${coords.join(" ")} ${w},${h}`} fill={`url(#${fillId})`} />
      <polyline
        points={coords.join(" ")}
        fill="none"
        stroke={stroke}
        strokeWidth="1.5"
        strokeLinejoin="round"
        strokeLinecap="round"
      />
    </svg>
  );
}

interface GlobalMarketsViewProps {
  active: boolean;
  onJumpResearch: (preset: { symbol: string; period?: Period }) => void;
  onJumpBacktest: (preset: WorkbenchPreset) => void;
}

export function GlobalMarketsView({
  active,
  onJumpResearch,
  onJumpBacktest,
}: GlobalMarketsViewProps) {
  const responsive = useResponsive();
  const gridCols = responsive["2xl"] ? 5 : responsive.xl ? 4 : responsive.lg ? 3 : responsive.sm ? 2 : 1;
  const macroGridCols = responsive.lg ? 4 : responsive.sm ? 2 : 1;

  const initialQuery = useMemo(() => getInitialTabParams("global"), []);

  const [snapshot, setSnapshot] = useState<GlobalMarketSnapshotResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [consecutiveErrors, setConsecutiveErrors] = useState(0);

  // Timeline state: null = latest live, string YYYY-MM-DD = historical snapshot (commits on release)
  const [asOfDate, setAsOfDate] = useState<string | null>(() => {
    const d = readDateParam(initialQuery, "as_of", "");
    return d || null;
  });
  const [sliderIdx, setSliderIdx] = useState<number>(-1);
  const [isDraggingSlider, setIsDraggingSlider] = useState(false);
  const [hoverSliderIdx, setHoverSliderIdx] = useState<number | null>(null);
  const { prefs: globalPrefs, setPref: setGlobalPref, updatePrefs: updateGlobalPrefs } =
    usePersistedRecord<GlobalMarketPrefs>(
      GLOBAL_PREFS_STORAGE_KEY,
      DEFAULT_GLOBAL_PREFS,
      sanitizeGlobalPrefs
    );
  const {
    klinePeriod,
    selectedIndicators,
    activeGroup,
    autoRefresh,
    showMacroDashboard,
    showMacroEconomy,
  } = globalPrefs;
  const setKlinePeriod = (v: GlobalKlinePeriod) => setGlobalPref("klinePeriod", v);
  const setActiveGroup = (v: string) => setGlobalPref("activeGroup", v);
  const setAutoRefresh = (v: boolean) => setGlobalPref("autoRefresh", v);
  const setShowMacroDashboard = (v: boolean | ((prev: boolean) => boolean)) =>
    setGlobalPref("showMacroDashboard", typeof v === "function" ? v(showMacroDashboard) : v);
  const setShowMacroEconomy = (v: boolean | ((prev: boolean) => boolean)) =>
    setGlobalPref("showMacroEconomy", typeof v === "function" ? v(showMacroEconomy) : v);

  useEffect(() => {
    const patch: Partial<GlobalMarketPrefs> = {};
    const urlGroup = initialQuery.get("group")?.trim();
    if (urlGroup) patch.activeGroup = urlGroup;
    if (initialQuery.has("period")) {
      patch.klinePeriod = readEnumParam<GlobalKlinePeriod>(
        initialQuery,
        "period",
        ["day", "1h", "5m", "1m"],
        "day"
      );
    }
    if (Object.keys(patch).length > 0) updateGlobalPrefs(patch);
  }, [initialQuery, updateGlobalPrefs]);
  const [favorites, setFavorites] = useState<string[]>(() => loadFavoriteIds());
  const favSaveSeqRef = useRef(0);

  // Hydrate favorites from SQLite (cairn_state.sqlite) and one-time migrate any legacy browser favorites
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await api.getGlobalMarketFavorites();
        if (cancelled) return;
        const dbItems = Array.isArray(res.items) ? res.items : [];
        if (dbItems.length > 0) {
          setFavorites(dbItems);
          try {
            window.localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(dbItems));
          } catch {
            // ignore storage errors
          }
        } else {
          const localItems = loadFavoriteIds();
          if (localItems.length > 0) {
            await api.saveGlobalMarketFavorites(localItems);
          }
        }
      } catch {
        // Keep local cache fallback silently if offline
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const favoriteSet = useMemo(() => new Set(favorites), [favorites]);

  const toggleFavorite = useCallback((assetId: string, e?: React.MouseEvent) => {
    e?.stopPropagation();
    setFavorites((prev) => {
      const next = prev.includes(assetId)
        ? prev.filter((id) => id !== assetId)
        : [...prev, assetId];
      try {
        window.localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(next));
      } catch {
        // ignore storage quota errors
      }
      const seq = ++favSaveSeqRef.current;
      void api
        .saveGlobalMarketFavorites(next)
        .then((saved) => {
          if (favSaveSeqRef.current === seq && Array.isArray(saved.items)) {
            setFavorites(saved.items);
          }
        })
        .catch(() => {
          // optimistic local cache remains intact
        });
      return next;
    });
  }, []);

  // Inline row-expanded K-line card state (click card to expand below its row; click again to collapse)
  const [expandedAssetId, setExpandedAssetId] = useState<string | null>(
    () => initialQuery.get("asset")?.trim() || null
  );
  const [klineData, setKlineData] = useState<GlobalMarketKlineResponse | null>(null);
  const [klineLoading, setKlineLoading] = useState(false);
  const [klineUpdatedAt, setKlineUpdatedAt] = useState<string | null>(null);
  const [klineError, setKlineError] = useState<string | null>(null);

  const expandedPanelRef = useRef<HTMLDivElement | null>(null);
  const macroExpandedRef = useRef<HTMLDivElement | null>(null);
  const klineSeqRef = useRef(0);
  const macroSeqRef = useRef(0);
  const snapSeqRef = useRef(0);

  // Inline row-expanded historical trend chart for the 7 macro/temperature dashboard cards
  const [expandedMacroId, setExpandedMacroId] = useState<string | null>(() =>
    initialQuery.get("asset")?.trim() ? null : initialQuery.get("macro")?.trim() || null
  );
  const [macroHistory, setMacroHistory] = useState<MacroHistoryResponse | null>(null);
  const [macroLoading, setMacroLoading] = useState(false);
  const [macroError, setMacroError] = useState<string | null>(null);

  useTabQuerySync(
    "global",
    active,
    {
      group: activeGroup !== "all" ? activeGroup : undefined,
      as_of: asOfDate ?? undefined,
      asset: expandedAssetId ?? undefined,
      period: expandedAssetId && klinePeriod !== "day" ? klinePeriod : undefined,
      macro: !expandedAssetId ? (expandedMacroId ?? undefined) : undefined,
    },
    (params) => {
      const nextGroup = params.get("group")?.trim() || "all";
      const nextAsOf = readDateParam(params, "as_of", "") || null;
      const nextAsset = params.get("asset")?.trim() || null;
      const nextPeriod = readEnumParam<GlobalKlinePeriod>(
        params,
        "period",
        ["day", "1h", "5m", "1m"],
        "day"
      );
      const nextMacro = nextAsset ? null : params.get("macro")?.trim() || null;
      setActiveGroup(nextGroup);
      setAsOfDate(nextAsOf);
      setExpandedAssetId(nextAsset);
      setKlinePeriod(nextPeriod);
      setExpandedMacroId(nextMacro);
    }
  );

  const loadSnapshot = useCallback(
    async (targetAsOf: string | null, forceRefresh = false, silent = false) => {
      const seq = ++snapSeqRef.current;
      if (!silent) {
        setLoading(true);
        setError(null);
      }
      try {
        const res = await api.getGlobalMarkets({ asOf: targetAsOf, forceRefresh });
        if (snapSeqRef.current !== seq) return;
        setSnapshot(res);
        setError(null);
        setConsecutiveErrors(0);
        if (res.available_dates.length > 0) {
          if (!targetAsOf) {
            setSliderIdx(res.available_dates.length - 1);
          } else {
            const idx = res.available_dates.indexOf(targetAsOf);
            if (idx >= 0) setSliderIdx(idx);
          }
        }
      } catch (err) {
        if (snapSeqRef.current !== seq) return;
        setError(err instanceof Error ? err.message : String(err));
        setConsecutiveErrors((prev) => Math.min(prev + 1, 5));
      } finally {
        if (snapSeqRef.current === seq && !silent) setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    void loadSnapshot(asOfDate, false, false);
  }, [asOfDate, loadSnapshot]);

  // Auto-refresh ONLY when tab is active and in live mode; respects backend TTL cache and backs off on errors
  const snapshotRefreshMs =
    active && autoRefresh && asOfDate === null
      ? consecutiveErrors === 0
        ? 30_000
        : consecutiveErrors === 1
        ? 60_000
        : consecutiveErrors === 2
        ? 120_000
        : 300_000
      : undefined;

  useInterval(() => {
    void loadSnapshot(null, false, true);
  }, snapshotRefreshMs);

  // Allow Esc key to collapse any currently expanded K-line or macro trend card cleanly
  useKeyPress("esc", () => {
    if (expandedAssetId) setExpandedAssetId(null);
    if (expandedMacroId) setExpandedMacroId(null);
  });

  const loadMacroHistory = useCallback(
    async (indicatorId: string, forceRefresh = false) => {
      const seq = ++macroSeqRef.current;
      setMacroLoading(true);
      setMacroError(null);
      try {
        const res = await api.getGlobalMacroHistory({
          indicatorId,
          asOf: asOfDate,
          days: 1095,
          forceRefresh,
        });
        if (macroSeqRef.current !== seq) return;
        setMacroHistory(res);
      } catch (err) {
        if (macroSeqRef.current !== seq) return;
        setMacroError(err instanceof Error ? err.message : String(err));
      } finally {
        if (macroSeqRef.current === seq) setMacroLoading(false);
      }
    },
    [asOfDate]
  );

  useEffect(() => {
    if (expandedMacroId) {
      void loadMacroHistory(expandedMacroId, false);
    }
  }, [expandedMacroId, loadMacroHistory]);

  const handleToggleMacroCard = (indicatorId: string) => {
    if (expandedMacroId === indicatorId) {
      setExpandedMacroId(null);
      return;
    }
    setExpandedAssetId(null);
    setMacroHistory(null);
    setMacroError(null);
    setExpandedMacroId(indicatorId);
    window.requestAnimationFrame(() => {
      macroExpandedRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  };

  // Load K-line only when a card is expanded
  const loadAssetKline = useCallback(
    async (forceRefresh = false, silent = false) => {
      if (!expandedAssetId) return;
      const seq = ++klineSeqRef.current;
      if (!silent) {
        setKlineLoading(true);
        setKlineError(null);
      }
      try {
        const tabMeta = GLOBAL_PERIOD_TABS.find((t) => t.id === klinePeriod);
        const res = await api.getGlobalMarketKline({
          assetId: expandedAssetId,
          period: klinePeriod,
          asOf: asOfDate,
          intradayOnly: Boolean(tabMeta?.intradayOnly && !asOfDate),
          indicators: selectedIndicators,
          forceRefresh,
        });
        if (klineSeqRef.current !== seq) return;
        setKlineData(res);
        setKlineUpdatedAt(
          new Date().toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" })
        );
      } catch (err) {
        if (klineSeqRef.current !== seq) return;
        if (!silent) {
          setKlineError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (klineSeqRef.current === seq && !silent) setKlineLoading(false);
      }
    },
    [expandedAssetId, klinePeriod, asOfDate, selectedIndicators]
  );

  useEffect(() => {
    if (expandedAssetId) {
      void loadAssetKline(false, false);
    } else {
      setKlineUpdatedAt(null);
    }
  }, [expandedAssetId, loadAssetKline]);

  // Silently auto-refresh expanded K-line in live mode (30s for 1m/5m, 62s for 1h/day; respects backend TTL dedup)
  const klineAutoRefreshMs =
    active && autoRefresh && asOfDate === null && expandedAssetId !== null
      ? klinePeriod === "1m" || klinePeriod === "5m"
        ? 30_000
        : 62_000
      : undefined;

  useInterval(() => {
    void loadAssetKline(false, true);
  }, klineAutoRefreshMs);

  const availableDates = snapshot?.available_dates ?? [];
  const totalDates = availableDates.length;
  const maxSliderIdx = Math.max(0, totalDates - 1);
  const currentSliderIdx = sliderIdx >= 0 ? Math.min(sliderIdx, maxSliderIdx) : maxSliderIdx;

  const jumpTimelineOffset = (daysBack: number) => {
    if (daysBack <= 0 || totalDates === 0) {
      setAsOfDate(null);
      setSliderIdx(maxSliderIdx);
      return;
    }
    const targetIdx = Math.max(0, totalDates - 1 - daysBack);
    setSliderIdx(targetIdx);
    setAsOfDate(availableDates[targetIdx]);
    if (klinePeriod === "1m" || klinePeriod === "5m") {
      setKlinePeriod("day");
    }
  };

  const commitSliderIdx = (idx: number) => {
    setIsDraggingSlider(false);
    if (totalDates === 0) return;
    const clamped = Math.max(0, Math.min(totalDates - 1, idx));
    setSliderIdx(clamped);
    if (clamped >= totalDates - 1) {
      setAsOfDate(null);
    } else {
      setAsOfDate(availableDates[clamped]);
      if (klinePeriod === "1m" || klinePeriod === "5m") {
        setKlinePeriod("day");
      }
    }
  };

  const visibleGroups = useMemo(() => {
    if (!snapshot || activeGroup === "favorites" || activeGroup === "macro_economy") return [];
    if (activeGroup === "all") return snapshot.groups;
    return snapshot.groups.filter((g) => g.id === activeGroup);
  }, [snapshot, activeGroup]);

  const macroEconomy = snapshot?.macro_economy ?? [];
  const sentimentGauges = snapshot?.sentiment_gauges ?? [];
  const macroRatios = snapshot?.macro_ratios ?? [];

  const favoriteItems = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.items.filter((x) => favoriteSet.has(x.id));
  }, [snapshot, favoriteSet]);

  const favoriteMacroItems = useMemo(() => {
    const allMacros = [...macroEconomy, ...macroRatios];
    return allMacros.filter((m) => favoriteSet.has(m.id));
  }, [macroEconomy, macroRatios, favoriteSet]);

  const totalFavoriteCount = favoriteItems.length + favoriteMacroItems.length;

  const orderedTemps = useMemo(() => {
    const temps = snapshot?.market_temperatures ?? {};
    return (["HK", "US", "CN"] as const)
      .map((m) => temps[m])
      .filter((x): x is NonNullable<typeof x> => Boolean(x));
  }, [snapshot]);

  const hasMacroDashboardData =
    orderedTemps.length > 0 ||
    sentimentGauges.length > 0 ||
    macroRatios.length > 0;

  const toggleIndicator = (id: string) => {
    const next = selectedIndicators.includes(id)
      ? selectedIndicators.filter((x) => x !== id)
      : [...selectedIndicators, id];
    setGlobalPref("selectedIndicators", next);
  };

  const handleToggleCard = (assetId: string) => {
    if (expandedAssetId === assetId) {
      setExpandedAssetId(null);
      return;
    }
    setExpandedMacroId(null);
    setKlineData(null);
    setKlineError(null);
    setExpandedAssetId(assetId);
    window.requestAnimationFrame(() => {
      expandedPanelRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  };

  // Floating below-track date bubble math
  const bubbleIdx = isDraggingSlider
    ? currentSliderIdx
    : hoverSliderIdx !== null
    ? hoverSliderIdx
    : null;
  const bubbleDate =
    bubbleIdx !== null && totalDates > 0 && bubbleIdx >= 0 && bubbleIdx < totalDates
      ? availableDates[bubbleIdx]
      : null;
  const bubblePct =
    bubbleIdx !== null && totalDates > 1 ? (bubbleIdx / (totalDates - 1)) * 100 : 100;
  const clampedBubblePct = Math.max(8, Math.min(92, bubblePct));

  const sliderDatePreview =
    totalDates > 0 && currentSliderIdx >= 0 && currentSliderIdx < totalDates
      ? availableDates[currentSliderIdx]
      : asOfDate ?? "最新";

  const renderAssetCard = (item: GlobalMarketItem) => {
    const isExpanded = expandedAssetId === item.id;
    const isFav = favoriteSet.has(item.id);
    const chgPct = item.change_pct ?? 0;
    const isUp = chgPct >= 0;

    return (
      <div
        key={item.id}
        role="button"
        tabIndex={0}
        aria-expanded={isExpanded}
        onClick={() => handleToggleCard(item.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            handleToggleCard(item.id);
          }
        }}
        className={`rounded-xl border p-3.5 transition cursor-pointer space-y-2 focus-visible:outline-2 focus-visible:outline-cyan-400 focus-visible:outline-offset-2 ${
          isExpanded
            ? "border-cyan-400/80 bg-cyan-500/12 ring-1 ring-cyan-400/35 shadow-lg shadow-cyan-500/10"
            : "border-slate-800/85 bg-[#0d1424]/90 hover:border-slate-700 hover:bg-slate-900/70"
        }`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-1">
              <span className="text-xs font-semibold text-slate-100 truncate">{item.name}</span>
              <HelpPopover entry={getGlobalAssetHelp(item.id, item.name, item.code)} />
            </div>
            <div className="text-[10px] font-mono-num text-slate-500 flex items-center gap-1.5 mt-0.5">
              <span>{item.code}</span>
              {item.unit && item.unit !== "%" && (
                <span className="text-slate-600">· {item.unit}</span>
              )}
            </div>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {item.change_pct !== null && (
              <span
                className={`px-1.5 py-0.5 rounded text-[11px] font-mono-num font-semibold ${
                  isUp ? "bg-emerald-500/14 text-emerald-400" : "bg-rose-500/14 text-rose-400"
                }`}
              >
                {formatSignedPct(item.change_pct)}
              </span>
            )}
            <button
              type="button"
              aria-label={isFav ? `取消收藏 ${item.name}` : `收藏 ${item.name}`}
              aria-pressed={isFav}
              title={isFav ? "取消收藏" : "点击收藏"}
              onClick={(e) => toggleFavorite(item.id, e)}
              onKeyDown={(e) => e.stopPropagation()}
              className={`p-1 rounded-md transition cursor-pointer ${
                isFav
                  ? "text-rose-400 hover:bg-rose-500/15"
                  : "text-slate-600 hover:text-rose-400 hover:bg-slate-800/80"
              }`}
            >
              <Heart className={`w-3.5 h-3.5 ${isFav ? "fill-rose-500 text-rose-400" : ""}`} />
            </button>
          </div>
        </div>

        <div className="flex items-baseline justify-between gap-2 font-mono-num">
          <span className="text-lg font-bold text-slate-100 tracking-tight">
            {formatPrice(item.price, item.decimals, item.unit)}
          </span>
          {item.change !== null && (
            <span className={`text-[11px] ${isUp ? "text-emerald-400/85" : "text-rose-400/85"}`}>
              {item.change >= 0 ? "+" : ""}
              {item.change.toFixed(Math.min(item.decimals, 3))}
            </span>
          )}
        </div>

        <MiniSparkline points={item.sparkline} positive={isUp} />

        <div className="flex items-center justify-between text-[10px] text-slate-500 font-mono-num pt-0.5">
          <span>{item.actual_date ?? "实时"}</span>
          <span
            className={`inline-flex items-center gap-0.5 font-sans ${
              isExpanded ? "text-cyan-300 font-medium" : "text-slate-400"
            }`}
          >
            {isExpanded ? (
              <>
                收起 K 线
                <ChevronUp className="w-3 h-3" />
              </>
            ) : (
              <>
                展开 K 线
                <ChevronDown className="w-3 h-3" />
              </>
            )}
          </span>
        </div>
      </div>
    );
  };

  const renderInlineExpandedCard = (item: GlobalMarketItem, colIndexInRow: number, colsInRow: number) => {
    // Pointer notch aligned directly beneath the clicked card's horizontal center
    const pointerPct = Math.max(6, Math.min(94, ((colIndexInRow + 0.5) / Math.max(1, colsInRow)) * 100));

    return (
      <div
        key={`expanded-${item.id}`}
        ref={expandedPanelRef}
        className="col-span-full relative pt-2"
      >
        {/* Subtle upward caret visually anchoring the expanded K-line card to the clicked card above */}
        <span
          aria-hidden="true"
          style={{ left: `${pointerPct}%` }}
          className="absolute top-[3px] -translate-x-1/2 h-3 w-3 rotate-45 border-l border-t border-cyan-400/55 bg-[#0b1324] z-10"
        />

        <div className="inline-kline-expand rounded-2xl border border-cyan-400/50 bg-[#0b1324]/98 p-4 shadow-2xl shadow-black/60 ring-1 ring-cyan-400/15 space-y-3">
          {/* Expanded Card Header */}
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <CandlestickChart className="w-4 h-4 text-cyan-400 shrink-0" />
              <span className="text-sm font-semibold text-slate-100">{item.name}</span>
              <span className="text-xs font-mono-num text-cyan-300">{item.code}</span>
              <HelpPopover entry={getGlobalAssetHelp(item.id, item.name, item.code)} />
              <button
                type="button"
                aria-label={favoriteSet.has(item.id) ? `取消收藏 ${item.name}` : `收藏 ${item.name}`}
                aria-pressed={favoriteSet.has(item.id)}
                title={favoriteSet.has(item.id) ? "取消收藏" : "加入收藏"}
                onClick={(e) => toggleFavorite(item.id, e)}
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[11px] transition cursor-pointer ${
                  favoriteSet.has(item.id)
                    ? "border-rose-500/40 bg-rose-500/15 text-rose-300 hover:bg-rose-500/25"
                    : "border-slate-700/80 bg-slate-900/70 text-slate-400 hover:text-rose-300 hover:border-rose-500/35"
                }`}
              >
                <Heart
                  className={`w-3 h-3 ${
                    favoriteSet.has(item.id) ? "fill-rose-500 text-rose-400" : ""
                  }`}
                />
                <span>{favoriteSet.has(item.id) ? "已收藏" : "收藏"}</span>
              </button>
              {item.price !== null && (
                <span className="font-mono-num text-xs font-semibold text-slate-200 ml-1">
                  {formatPrice(item.price, item.decimals, item.unit)}
                  {item.change_pct !== null && (
                    <span
                      className={`ml-1.5 ${
                        item.change_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                      }`}
                    >
                      {formatSignedPct(item.change_pct)}
                    </span>
                  )}
                </span>
              )}
              {asOfDate ? (
                <span className="px-2 py-0.5 rounded-full bg-amber-500/15 border border-amber-400/35 text-[10px] font-mono-num text-amber-200">
                  截至 {asOfDate}
                </span>
              ) : (
                autoRefresh &&
                klineUpdatedAt && (
                  <span
                    title={
                      klinePeriod === "1m" || klinePeriod === "5m"
                        ? "已开启每 30 秒静默自动刷新"
                        : "已开启每 60 秒静默自动刷新"
                    }
                    className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-emerald-500/10 border border-emerald-500/25 text-[10px] font-mono-num text-emerald-300"
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
                    {klinePeriod === "1m" || klinePeriod === "5m" ? "30s" : "60s"} 自动刷新 · {klineUpdatedAt}
                  </span>
                )
              )}
              {klineLoading && <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {/* Period Switcher: Daily (default) / 1h / Today 5m / Today 1m */}
              <div className="inline-flex rounded-lg bg-slate-950 p-0.5 border border-slate-800 text-[11px]">
                {GLOBAL_PERIOD_TABS.map((tab) => {
                  const disabled = Boolean(tab.intradayOnly && asOfDate);
                  const activeTab = klinePeriod === tab.id;
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      disabled={disabled}
                      title={disabled ? "历史日期回溯请使用日线或小时线" : tab.hint}
                      onClick={() => setKlinePeriod(tab.id)}
                      className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md font-medium transition cursor-pointer disabled:opacity-35 disabled:cursor-not-allowed ${
                        activeTab
                          ? "bg-slate-800 text-cyan-300"
                          : "text-slate-400 hover:text-slate-200"
                      }`}
                    >
                      {tab.intradayOnly && <Clock className="w-3 h-3" />}
                      {tab.label}
                    </button>
                  );
                })}
              </div>

              {item.research_symbol && (
                <>
                  <button
                    type="button"
                    onClick={() =>
                      onJumpResearch({
                        symbol: item.research_symbol!,
                        period: klinePeriod === "1h" ? "1h" : "day",
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2.5 py-1 text-[11px] text-slate-300 hover:text-cyan-200 hover:border-cyan-500/40 transition cursor-pointer"
                  >
                    长桥研究 ({item.research_symbol})
                    <ArrowUpRight className="w-3 h-3" />
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      onJumpBacktest({
                        symbol: item.research_symbol!,
                        period: klinePeriod === "1h" ? "1h" : "day",
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg border border-cyan-500/30 bg-cyan-500/10 px-2.5 py-1 text-[11px] text-cyan-200 hover:bg-cyan-500/20 transition cursor-pointer"
                  >
                    回测
                    <ArrowUpRight className="w-3 h-3" />
                  </button>
                </>
              )}

              <button
                type="button"
                onClick={() => setExpandedAssetId(null)}
                aria-label="收起 K 线卡片"
                title="收起 (再次点击卡片或按 Esc 也可收起)"
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2 py-1 text-[11px] text-slate-400 hover:text-slate-100 hover:bg-slate-800 transition cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
                收起
              </button>
            </div>
          </div>

          {/* Indicator Toggle Strip */}
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-slate-500 mr-1">指标叠加:</span>
            {QUICK_INDICATORS.map((opt) => {
              const on = selectedIndicators.includes(opt.id);
              return (
                <div
                  key={opt.id}
                  className={`inline-flex items-center gap-1 rounded-md border pl-2 pr-1 py-0.5 text-[11px] transition ${
                    on
                      ? "bg-cyan-500/14 text-cyan-200 border-cyan-500/35"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => toggleIndicator(opt.id)}
                    className="inline-flex items-center gap-1 cursor-pointer"
                  >
                    <span
                      className={`inline-flex h-3 w-3 items-center justify-center rounded border ${
                        on ? "bg-cyan-400/25 border-cyan-400 text-cyan-200" : "border-slate-700"
                      }`}
                    >
                      {on && <Check className="w-2 h-2" />}
                    </span>
                    <span>{opt.label}</span>
                  </button>
                  <HelpPopover entry={getIndicatorHelp(opt.id)} />
                </div>
              );
            })}
            <span className="ml-auto text-[10px] text-slate-500 hidden md:inline">
              再次点击上方卡片即可收起 · 顶部时间轴可直接拖动回溯
            </span>
          </div>

          {klineError ? (
            <div className="rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
              {klineError}
            </div>
          ) : (
            <KlineChart
              symbol={klineData?.asset.code ?? item.code}
              symbolName={klineData?.asset.name ?? item.name}
              period={klineData?.period ?? klinePeriod}
              timezone={klineData?.timezone ?? "Asia/Shanghai"}
              bars={klineData?.bars ?? EMPTY_BARS}
              indicators={klineData?.indicators}
              showVolume={selectedIndicators.includes("vol")}
              height={400}
            />
          )}
        </div>
      </div>
    );
  };

  const renderMacroExpandedCard = (indicatorId: string, colIdx: number, totalCols: number) => {
    const pointerPct = Math.max(8, Math.min(92, ((colIdx + 0.5) / Math.max(1, totalCols)) * 100));
    const isFav = favoriteSet.has(indicatorId);
    const canFavorite = !indicatorId.startsWith("TEMP_") && indicatorId !== "CNN_FNG" && indicatorId !== "CRYPTO_FNG";
    return (
      <div
        key={`macro-expanded-${indicatorId}`}
        ref={macroExpandedRef}
        className="col-span-full relative pt-2"
      >
        <span
          aria-hidden="true"
          style={{ left: `${pointerPct}%` }}
          className="absolute top-[3px] -translate-x-1/2 h-3 w-3 rotate-45 border-l border-t border-cyan-400/55 bg-[#0b1324] z-10"
        />
        <div className="inline-kline-expand rounded-2xl border border-cyan-400/50 bg-[#0b1324]/98 p-4 shadow-2xl shadow-black/60 ring-1 ring-cyan-400/15 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 pb-2.5">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <LineChart className="w-4 h-4 text-cyan-400 shrink-0" />
              <span className="text-sm font-semibold text-slate-100">
                {macroHistory?.title ?? macroFallbackTitle(indicatorId)}
              </span>
              {canFavorite && (
                <button
                  type="button"
                  aria-label={isFav ? "取消收藏" : "加入收藏"}
                  aria-pressed={isFav}
                  onClick={(e) => toggleFavorite(indicatorId, e)}
                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[11px] transition cursor-pointer ${
                    isFav
                      ? "border-rose-500/40 bg-rose-500/15 text-rose-300 hover:bg-rose-500/25"
                      : "border-slate-700/80 bg-slate-900/70 text-slate-400 hover:text-rose-300 hover:border-rose-500/35"
                  }`}
                >
                  <Heart className={`w-3 h-3 ${isFav ? "fill-rose-500 text-rose-400" : ""}`} />
                  <span>{isFav ? "已收藏" : "收藏"}</span>
                </button>
              )}
              {asOfDate && (
                <span className="px-2 py-0.5 rounded-full bg-amber-500/15 border border-amber-400/35 text-[10px] font-mono-num text-amber-200">
                  截至 {asOfDate}
                </span>
              )}
              {macroLoading && <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />}
            </div>
            <button
              type="button"
              onClick={() => setExpandedMacroId(null)}
              aria-label="收起历史走势"
              title="收起 (再次点击卡片或按 Esc 也可收起)"
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2 py-1 text-[11px] text-slate-400 hover:text-slate-100 hover:bg-slate-800 transition cursor-pointer"
            >
              <X className="w-3.5 h-3.5" />
              收起
            </button>
          </div>

          {macroError ? (
            <div className="rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
              {macroError}
            </div>
          ) : macroLoading && !macroHistory ? (
            <div className="py-14 flex items-center justify-center gap-2 text-xs text-slate-400">
              <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
              正在加载近 3 年历史走势...
            </div>
          ) : macroHistory ? (
            <MacroHistoryChart data={macroHistory} height={300} />
          ) : null}
        </div>
      </div>
    );
  };

  const renderMacroRatioCard = (r: {
    id: string;
    badge: string;
    title: string;
    value: string;
    status: string;
    detail: string;
  }) => {
    const isExpanded = expandedMacroId === r.id;
    const isFav = favoriteSet.has(r.id);
    return (
      <div
        key={r.id}
        role="button"
        tabIndex={0}
        aria-expanded={isExpanded}
        onClick={() => handleToggleMacroCard(r.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            handleToggleMacroCard(r.id);
          }
        }}
        className={`rounded-xl border px-4 py-3 flex flex-col justify-between gap-2 transition cursor-pointer focus-visible:outline-2 focus-visible:outline-cyan-400 focus-visible:outline-offset-2 ${
          isExpanded
            ? "border-cyan-400/80 bg-cyan-500/12 ring-1 ring-cyan-400/35 shadow-lg shadow-cyan-500/10"
            : "border-slate-800/85 bg-[#0d1424]/95 hover:border-slate-700 hover:bg-slate-900/75"
        }`}
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <span
              className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold shrink-0 ${gaugeBadgeStyle(
                r.id
              )}`}
            >
              {r.badge}
            </span>
            <span className="text-xs font-semibold text-slate-200 truncate">{r.title}</span>
            <HelpPopover entry={getGlobalAssetHelp(r.id, r.title, r.badge)} />
          </div>
          <button
            type="button"
            aria-label={isFav ? `取消收藏 ${r.title}` : `收藏 ${r.title}`}
            aria-pressed={isFav}
            title={isFav ? "取消收藏" : "点击收藏"}
            onClick={(e) => toggleFavorite(r.id, e)}
            onKeyDown={(e) => e.stopPropagation()}
            className={`p-1 rounded-md transition cursor-pointer shrink-0 ${
              isFav
                ? "text-rose-400 hover:bg-rose-500/15"
                : "text-slate-600 hover:text-rose-400 hover:bg-slate-800/80"
            }`}
          >
            <Heart className={`w-3.5 h-3.5 ${isFav ? "fill-rose-500 text-rose-400" : ""}`} />
          </button>
        </div>
        <div className="flex items-baseline justify-between gap-2">
          <span className="text-lg font-bold font-mono-num text-slate-100 tracking-tight">
            {r.value}
          </span>
          <span className="text-[11px] font-medium text-cyan-300/90 truncate">{r.status}</span>
        </div>
        <div className="flex items-center justify-between gap-2 text-[10px] font-mono-num text-slate-500">
          <span className="truncate">{r.detail}</span>
          <span
            className={`inline-flex items-center gap-0.5 font-sans shrink-0 ${
              isExpanded ? "text-cyan-300 font-medium" : "text-slate-500"
            }`}
          >
            {isExpanded ? (
              <>
                收起
                <ChevronUp className="w-3 h-3" />
              </>
            ) : (
              <>
                走势
                <ChevronDown className="w-3 h-3" />
              </>
            )}
          </span>
        </div>
      </div>
    );
  };

  const renderCardGrid = (items: GlobalMarketItem[]) => {
    const expandedIdx = expandedAssetId ? items.findIndex((x) => x.id === expandedAssetId) : -1;
    const expandedItem = expandedIdx >= 0 ? items[expandedIdx] : null;
    const rowEndIdx =
      expandedIdx >= 0
        ? Math.min(items.length - 1, Math.floor(expandedIdx / gridCols) * gridCols + gridCols - 1)
        : -1;
    const colInRow = expandedIdx >= 0 ? expandedIdx % gridCols : 0;

    return (
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5 gap-3">
        {expandedItem && rowEndIdx >= 0 ? (
          <>
            {items.slice(0, rowEndIdx + 1).map(renderAssetCard)}
            {renderInlineExpandedCard(expandedItem, colInRow, gridCols)}
            {items.slice(rowEndIdx + 1).map(renderAssetCard)}
          </>
        ) : (
          items.map(renderAssetCard)
        )}
      </div>
    );
  };

  return (
    <div className="space-y-4 sticky-timeline-parent">
      {/* Compact Non-Sticky Top Summary Strip */}
      <div className="flex flex-wrap items-center justify-between gap-3 px-1">
        <div className="flex flex-wrap items-center gap-2">
          <Globe className="w-4 h-4 text-cyan-400" />
          <h2 className="text-sm font-semibold text-slate-100">全球市场行情总览</h2>
          <span
            className={`px-2 py-0.5 rounded-full text-[10px] font-medium border ${
              asOfDate
                ? "bg-amber-500/15 text-amber-200 border-amber-400/40"
                : "bg-emerald-500/12 text-emerald-300 border-emerald-500/30"
            }`}
          >
            {asOfDate ? `历史回溯 · ${asOfDate}` : "最新行情 · 零长桥配额"}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {asOfDate ? (
            <button
              type="button"
              onClick={() => jumpTimelineOffset(0)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/35 px-2.5 py-1 text-xs font-medium text-emerald-200 hover:bg-emerald-500/25 transition cursor-pointer"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              回到最新行情
            </button>
          ) : (
            <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-400 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={autoRefresh}
                onChange={(e) => setAutoRefresh(e.target.checked)}
                className="h-3.5 w-3.5 accent-cyan-400 rounded cursor-pointer"
              />
              <span>30s 自动刷新</span>
            </label>
          )}

          <button
            type="button"
            disabled={loading}
            onClick={() => {
              void loadSnapshot(asOfDate, true);
              if (expandedAssetId) void loadAssetKline(true);
              if (expandedMacroId) void loadMacroHistory(expandedMacroId, true);
            }}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/80 px-2.5 py-1 text-xs text-slate-300 hover:text-slate-100 hover:border-slate-600 transition cursor-pointer disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin text-cyan-400" : ""}`} />
            刷新
          </button>
        </div>
      </div>

      {/* State-Aware Sticky Timeline & Sector Filter Bar (stays live & interactive while K-line card is expanded!) */}
      <div className="sticky-timeline-shell">
        <div className="sticky-timeline-bar rounded-xl border border-slate-800/90 bg-[#0d1424]/92 backdrop-blur-md px-3.5 py-2.5 space-y-2">
          {/* Row 1: Timeline Date + Slider (with below-track following bubble) + Quick Jumps + DatePicker */}
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <div className="flex items-center gap-1.5 text-xs shrink-0">
              <History className="w-3.5 h-3.5 text-cyan-400" />
              <span className="font-medium text-slate-200 hidden sm:inline">时间轴</span>
              <span className="font-mono-num text-[11px] px-2 py-0.5 rounded bg-slate-800/90 text-cyan-300">
                {asOfDate ? asOfDate : `最新 (${availableDates[totalDates - 1] ?? "实时"})`}
              </span>
            </div>

            {totalDates > 1 && (
              <div className="flex items-center gap-2 flex-1 min-w-[200px]">
                <span className="text-[10px] font-mono-num text-slate-500 shrink-0 hidden md:inline">
                  {availableDates[0]}
                </span>

                <div
                  className="relative flex-1 flex items-center"
                  onMouseMove={(e) => {
                    if (isDraggingSlider || totalDates <= 1) return;
                    const rect = e.currentTarget.getBoundingClientRect();
                    if (rect.width <= 0) return;
                    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
                    setHoverSliderIdx(Math.round(ratio * (totalDates - 1)));
                  }}
                  onMouseLeave={() => setHoverSliderIdx(null)}
                >
                  <input
                    type="range"
                    min={0}
                    max={totalDates - 1}
                    value={currentSliderIdx}
                    aria-label="历史行情时间轴日期"
                    aria-valuetext={formatDateWithWeekday(sliderDatePreview)}
                    style={
                      {
                        "--attr-min": 0,
                        "--attr-max": Math.max(1, totalDates - 1),
                        "--control-value": currentSliderIdx,
                      } as React.CSSProperties
                    }
                    onPointerDown={() => setIsDraggingSlider(true)}
                    onChange={(e) => {
                      setIsDraggingSlider(true);
                      setSliderIdx(Number(e.target.value));
                    }}
                    onPointerUp={() => commitSliderIdx(currentSliderIdx)}
                    onTouchEnd={() => commitSliderIdx(currentSliderIdx)}
                    onKeyUp={(e) => {
                      if (
                        e.key === "ArrowLeft" ||
                        e.key === "ArrowRight" ||
                        e.key === "Home" ||
                        e.key === "End"
                      ) {
                        commitSliderIdx(currentSliderIdx);
                      }
                    }}
                    className="cairn-range flex-1"
                  />

                  {bubbleDate && (
                    <div
                      style={{ left: `${clampedBubblePct}%` }}
                      className={`pointer-events-none absolute top-[calc(100%+4px)] -translate-x-1/2 z-30 whitespace-nowrap rounded-lg border px-2.5 py-1 text-[11px] font-mono-num shadow-xl shadow-black/75 transition-[opacity] duration-100 ${
                        isDraggingSlider
                          ? "border-cyan-400/70 bg-[#081326]/98 text-cyan-200 ring-1 ring-cyan-400/30"
                          : "border-slate-700/90 bg-[#0b1324]/95 text-slate-200"
                      }`}
                    >
                      <span
                        className={`absolute -top-1 left-1/2 -translate-x-1/2 h-2 w-2 rotate-45 border-l border-t ${
                          isDraggingSlider
                            ? "border-cyan-400/70 bg-[#081326]"
                            : "border-slate-700/90 bg-[#0b1324]"
                        }`}
                      />
                      <span className="relative inline-flex items-center gap-1.5">
                        <span className="font-semibold">{formatDateWithWeekday(bubbleDate)}</span>
                        {isDraggingSlider && (
                          <span className="font-sans text-[10px] text-cyan-400/85">松手刷新</span>
                        )}
                      </span>
                    </div>
                  )}
                </div>

                <span className="text-[10px] font-mono-num text-slate-400 shrink-0 w-[68px] text-right">
                  {sliderDatePreview}
                </span>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-1 text-[11px] shrink-0">
              {[
                { label: "最新", back: 0 },
                { label: "1周", back: 5 },
                { label: "1月", back: 22 },
                { label: "3月", back: 65 },
                { label: "半年", back: 125 },
                { label: "1年", back: 250 },
                { label: "3年", back: 750 },
              ].map((btn) => {
                const isActive =
                  (btn.back === 0 && asOfDate === null) ||
                  (btn.back > 0 &&
                    totalDates > 0 &&
                    asOfDate === availableDates[Math.max(0, totalDates - 1 - btn.back)]);
                return (
                  <button
                    key={btn.label}
                    type="button"
                    onClick={() => jumpTimelineOffset(btn.back)}
                    className={`px-2 py-0.5 rounded-md border transition cursor-pointer ${
                      isActive
                        ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/45"
                        : "bg-slate-950/60 text-slate-400 border-slate-800 hover:text-slate-200 hover:border-slate-700"
                    }`}
                  >
                    {btn.label}
                  </button>
                );
              })}

              <DatePicker
                value={asOfDate ?? ""}
                min={availableDates[0]}
                max={availableDates[totalDates - 1]}
                placeholder="选日期"
                align="right"
                buttonClassName="py-0.5 px-2 text-[11px]"
                onChange={(v) => {
                  if (!v) {
                    jumpTimelineOffset(0);
                  } else {
                    setAsOfDate(v);
                    const foundIdx = availableDates.findIndex((d) => d >= v);
                    if (foundIdx >= 0) setSliderIdx(foundIdx);
                    if (klinePeriod === "1m" || klinePeriod === "5m") setKlinePeriod("day");
                  }
                }}
              />
            </div>
          </div>

          {/* Row 2: Compact Sector Filter Chips (including flat Favorites view) */}
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 overflow-x-auto pb-0.5">
              <button
                type="button"
                onClick={() => setActiveGroup("favorites")}
                className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-md text-[11px] font-medium border whitespace-nowrap transition cursor-pointer ${
                  activeGroup === "favorites"
                    ? "bg-rose-500/18 text-rose-200 border-rose-500/45"
                    : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-rose-200 hover:border-rose-500/30"
                }`}
              >
                <Heart
                  className={`w-3 h-3 ${
                    activeGroup === "favorites" || totalFavoriteCount > 0
                      ? "fill-rose-500 text-rose-400"
                      : ""
                  }`}
                />
                <span>收藏 ({totalFavoriteCount})</span>
              </button>
              <button
                type="button"
                onClick={() => setActiveGroup("all")}
                className={`px-2.5 py-0.5 rounded-md text-[11px] font-medium border whitespace-nowrap transition cursor-pointer ${
                  activeGroup === "all"
                    ? "bg-cyan-500/18 text-cyan-200 border-cyan-500/40"
                    : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                }`}
              >
                全部 ({(snapshot?.items.length ?? 0) + macroEconomy.length})
              </button>
              {macroEconomy.length > 0 && (
                <button
                  type="button"
                  onClick={() => setActiveGroup("macro_economy")}
                  className={`px-2.5 py-0.5 rounded-md text-[11px] font-medium border whitespace-nowrap transition cursor-pointer ${
                    activeGroup === "macro_economy"
                      ? "bg-cyan-500/18 text-cyan-200 border-cyan-500/40"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                  }`}
                >
                  中美宏观
                </button>
              )}
              {(snapshot?.groups ?? []).map((g) => (
                <button
                  key={g.id}
                  type="button"
                  onClick={() => setActiveGroup(g.id)}
                  className={`px-2.5 py-0.5 rounded-md text-[11px] font-medium border whitespace-nowrap transition cursor-pointer ${
                    activeGroup === g.id
                      ? "bg-cyan-500/18 text-cyan-200 border-cyan-500/40"
                      : "bg-slate-900/70 text-slate-400 border-slate-800 hover:text-slate-200"
                  }`}
                >
                  {g.title}
                </button>
              ))}
            </div>
            <span className="text-[11px] text-slate-500 shrink-0 hidden lg:inline">
              点 ♥ 收藏 · 点击卡片下方原地展开 K 线
            </span>
          </div>
        </div>
      </div>

      {error && (
        <div className="flex items-start gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 px-4 py-3 text-xs text-rose-200">
          <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
          <span>{error}</span>
        </div>
      )}

      {!error && snapshot?.warning && (
        <div className="flex items-start gap-2.5 rounded-xl border border-amber-500/35 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
          <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
          <span>{snapshot.warning}</span>
        </div>
      )}

      {/* Market Temperature & Global Macro Sentiment Dashboard (hidden in Favorites-only / single macro view) */}
      {activeGroup !== "favorites" && activeGroup !== "macro_economy" && hasMacroDashboardData && (
        <section className="space-y-2.5">
          <div className="flex items-center justify-between gap-2 px-0.5">
            <div className="flex items-center gap-2">
              <Flame className="w-3.5 h-3.5 text-amber-400" />
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-200">
                市场温度与宏观情绪仪表盘
              </h3>
              <span className="text-[11px] text-slate-500 hidden sm:inline">
                {asOfDate
                  ? `历史情绪与比值已同步回溯至 ${asOfDate}`
                  : "三地市场温度 · CNN/加密恐慌贪婪 · 金银比 · 中美 10Y 利差"}
              </span>
            </div>
            <button
              type="button"
              onClick={() => setShowMacroDashboard((v) => !v)}
              className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-slate-200 transition cursor-pointer"
            >
              {showMacroDashboard ? (
                <>
                  收起
                  <ChevronUp className="w-3.5 h-3.5" />
                </>
              ) : (
                <>
                  展开
                  <ChevronDown className="w-3.5 h-3.5" />
                </>
              )}
            </button>
          </div>

          {showMacroDashboard && (() => {
            const expandedTempIdx = !asOfDate
              ? orderedTemps.findIndex((t) => `TEMP_${t.market}` === expandedMacroId)
              : -1;

            const row2Ids = [...sentimentGauges.map((g) => g.id), ...macroRatios.map((r) => r.id)];
            const expandedRow2Idx = expandedMacroId ? row2Ids.indexOf(expandedMacroId) : -1;

            return (
              <div className="space-y-3">
                {/* Row 1: HK / US / CN Market Temperature Progress Cards (live & historical as_of, clickable for 3Y chart!) */}
                {orderedTemps.length > 0 && (
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    {orderedTemps.map((t) => {
                      const macroId = `TEMP_${t.market}`;
                      const isExpanded = expandedMacroId === macroId;
                      return (
                        <div
                          key={t.market}
                          role="button"
                          tabIndex={0}
                          aria-expanded={isExpanded}
                          onClick={() => handleToggleMacroCard(macroId)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              handleToggleMacroCard(macroId);
                            }
                          }}
                          className={`rounded-xl border px-4 py-3 space-y-2 transition cursor-pointer focus-visible:outline-2 focus-visible:outline-cyan-400 focus-visible:outline-offset-2 ${
                            isExpanded
                              ? "border-cyan-400/80 bg-cyan-500/12 ring-1 ring-cyan-400/35 shadow-lg shadow-cyan-500/10"
                              : "border-slate-800/85 bg-[#0d1424]/95 hover:border-slate-700 hover:bg-slate-900/75"
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2">
                            <div className="flex items-center gap-2 min-w-0">
                              <span
                                className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold shrink-0 ${marketBadgeStyle(
                                  t.market
                                )}`}
                              >
                                {t.market}
                              </span>
                              <span className="text-xs font-semibold text-slate-200 truncate">
                                {t.market === "HK"
                                  ? "港股市场温度"
                                  : t.market === "US"
                                  ? "美股市场温度"
                                  : "A 股市场温度"}
                              </span>
                              <HelpPopover
                                entry={getGlobalAssetHelp("MARKET_TEMP", "市场温度", t.market)}
                              />
                            </div>
                            <span className="text-base font-bold font-mono-num text-slate-100 shrink-0">
                              {t.temperature}
                              <span className="text-[11px] font-normal text-slate-500"> / 100</span>
                            </span>
                          </div>
                          <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                            <div
                              className={`h-full rounded-full transition-all ${scoreBarColor(
                                t.temperature
                              )}`}
                              style={{ width: `${Math.max(4, Math.min(100, t.temperature))}%` }}
                            />
                          </div>
                          <div className="flex items-center justify-between text-[11px] text-slate-400 gap-2">
                            <span className="truncate">{t.description || "综合估值与市场情绪"}</span>
                            <div className="flex items-center gap-2 shrink-0">
                              <span className="font-mono-num">
                                估值 <strong className="text-slate-200">{t.valuation}</strong> · 情绪{" "}
                                <strong className="text-slate-200">{t.sentiment}</strong>
                              </span>
                              <span
                                className={`inline-flex items-center gap-0.5 text-[10px] ${
                                  isExpanded ? "text-cyan-300 font-medium" : "text-slate-500"
                                }`}
                              >
                                {isExpanded ? (
                                  <>
                                    收起
                                    <ChevronUp className="w-3 h-3" />
                                  </>
                                ) : (
                                  <>
                                    走势
                                    <ChevronDown className="w-3 h-3" />
                                  </>
                                )}
                              </span>
                            </div>
                          </div>
                        </div>
                      );
                    })}
                    {expandedTempIdx >= 0 &&
                      expandedMacroId &&
                      renderMacroExpandedCard(expandedMacroId, expandedTempIdx, orderedTemps.length)}
                  </div>
                )}

                {/* Row 2: Global Sentiment Gauges (CNN / Crypto F&G) + Derived Macro Ratios (4 balanced columns) */}
                {(sentimentGauges.length > 0 || macroRatios.length > 0) && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-3">
                    {sentimentGauges.map((g) => {
                      const isExpanded = expandedMacroId === g.id;
                      return (
                        <div
                          key={g.id}
                          role="button"
                          tabIndex={0}
                          aria-expanded={isExpanded}
                          onClick={() => handleToggleMacroCard(g.id)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              handleToggleMacroCard(g.id);
                            }
                          }}
                          className={`rounded-xl border px-4 py-3 space-y-2 transition cursor-pointer focus-visible:outline-2 focus-visible:outline-cyan-400 focus-visible:outline-offset-2 ${
                            isExpanded
                              ? "border-cyan-400/80 bg-cyan-500/12 ring-1 ring-cyan-400/35 shadow-lg shadow-cyan-500/10"
                              : "border-slate-800/85 bg-[#0d1424]/95 hover:border-slate-700 hover:bg-slate-900/75"
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2">
                            <div className="flex items-center gap-1.5 min-w-0">
                              <span
                                className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold shrink-0 ${gaugeBadgeStyle(
                                  g.id
                                )}`}
                              >
                                {g.badge}
                              </span>
                              <span className="text-xs font-semibold text-slate-200 truncate">
                                {g.title}
                              </span>
                              <HelpPopover entry={getGlobalAssetHelp(g.id, g.title, g.badge)} />
                            </div>
                            <span className="text-base font-bold font-mono-num text-slate-100 shrink-0">
                              {g.score}
                              <span className="text-[11px] font-normal text-slate-500">
                                {" "}
                                / {g.max_score}
                              </span>
                            </span>
                          </div>
                          <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                            <div
                              className={`h-full rounded-full transition-all ${scoreBarColor(
                                g.score
                              )}`}
                              style={{ width: `${Math.max(4, Math.min(100, g.score))}%` }}
                            />
                          </div>
                          <div className="flex items-center justify-between text-[11px] text-slate-400 gap-2">
                            <span className="font-medium text-slate-200 shrink-0">{g.status}</span>
                            <div className="flex items-center gap-2 min-w-0">
                              <span className="font-mono-num text-[10px] text-slate-500 truncate">
                                {g.detail}
                              </span>
                              <span
                                className={`inline-flex items-center gap-0.5 text-[10px] shrink-0 ${
                                  isExpanded ? "text-cyan-300 font-medium" : "text-slate-500"
                                }`}
                              >
                                {isExpanded ? (
                                  <ChevronUp className="w-3 h-3" />
                                ) : (
                                  <ChevronDown className="w-3 h-3" />
                                )}
                              </span>
                            </div>
                          </div>
                        </div>
                      );
                    })}

                    {macroRatios.map(renderMacroRatioCard)}

                    {expandedRow2Idx >= 0 &&
                      expandedMacroId &&
                      renderMacroExpandedCard(expandedMacroId, expandedRow2Idx, row2Ids.length)}
                  </div>
                )}
              </div>
            );
          })()}
        </section>
      )}

      {/* Dedicated CN & US Macro Economy Section (Inflation, Fed Rate, M2/M1, PMI — 8 cards in 4x2 grid) */}
      {(activeGroup === "all" || activeGroup === "macro_economy") && macroEconomy.length > 0 && (() => {
        const expIdx = expandedMacroId ? macroEconomy.findIndex((m) => m.id === expandedMacroId) : -1;
        const rowEndIdx =
          expIdx >= 0
            ? Math.min(macroEconomy.length - 1, Math.floor(expIdx / macroGridCols) * macroGridCols + macroGridCols - 1)
            : -1;
        const colInRow = expIdx >= 0 ? expIdx % macroGridCols : 0;

        return (
          <section className="space-y-2.5">
            <div className="flex items-center justify-between gap-2 px-0.5">
              <div className="flex items-center gap-2">
                <Gauge className="w-3.5 h-3.5 text-cyan-400" />
                <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-200">
                  中美宏观经济
                </h3>
                <span className="text-[11px] text-slate-500 hidden sm:inline">
                  通胀 (CPI/PPI) · 利率与货币 (Fed/M2) · 景气度 (中美 PMI) · 点击展开近 3 年走势
                </span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-[10px] text-slate-600">{macroEconomy.length} 项</span>
                {activeGroup === "all" && (
                  <button
                    type="button"
                    onClick={() => setShowMacroEconomy((v) => !v)}
                    className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-slate-200 transition cursor-pointer"
                  >
                    {showMacroEconomy ? (
                      <>
                        收起
                        <ChevronUp className="w-3.5 h-3.5" />
                      </>
                    ) : (
                      <>
                        展开
                        <ChevronDown className="w-3.5 h-3.5" />
                      </>
                    )}
                  </button>
                )}
              </div>
            </div>

            {(showMacroEconomy || activeGroup === "macro_economy") && (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4 gap-3">
                {expIdx >= 0 && expandedMacroId && rowEndIdx >= 0 ? (
                  <>
                    {macroEconomy.slice(0, rowEndIdx + 1).map(renderMacroRatioCard)}
                    {renderMacroExpandedCard(expandedMacroId, colInRow, macroGridCols)}
                    {macroEconomy.slice(rowEndIdx + 1).map(renderMacroRatioCard)}
                  </>
                ) : (
                  macroEconomy.map(renderMacroRatioCard)
                )}
              </div>
            )}
          </section>
        );
      })()}

      {/* Full-Viewport Global Market Cards with Inline Row-Below Expansion */}
      {loading && !snapshot ? (
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] py-16 flex items-center justify-center gap-2 text-xs text-slate-400">
          <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
          正在同步全球股指、贵金属、原油、汇率与债市行情...
        </div>
      ) : activeGroup === "favorites" ? (
        totalFavoriteCount === 0 ? (
          <div className="rounded-xl border border-slate-800/85 bg-[#0d1424]/90 py-16 px-6 flex flex-col items-center justify-center text-center gap-3">
            <div className="h-10 w-10 rounded-full bg-rose-500/12 border border-rose-500/30 flex items-center justify-center">
              <Heart className="w-5 h-5 text-rose-400" />
            </div>
            <div className="space-y-1">
              <p className="text-sm font-semibold text-slate-200">还没有收藏任何行情或宏观卡片</p>
              <p className="text-xs text-slate-400 max-w-md">
                点击任意市场行情或中美宏观卡片右上角的 ♥ 图标即可收藏；收藏后的指标会全部平铺汇总在这里，无需按板块翻找。
              </p>
            </div>
            <button
              type="button"
              onClick={() => setActiveGroup("all")}
              className="mt-1 inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-500/25 transition cursor-pointer"
            >
              前往全部板块点亮收藏
            </button>
          </div>
        ) : (
          <section className="space-y-2.5">
            <div className="flex items-baseline justify-between gap-2 px-0.5">
              <div className="flex items-center gap-2">
                <Heart className="w-3.5 h-3.5 fill-rose-500 text-rose-400" />
                <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-200">
                  我的收藏
                </h3>
                <span className="text-[11px] text-slate-500">
                  所有已收藏行情与宏观指标平铺展示 · 不按板块分组
                </span>
              </div>
              <span className="text-[10px] text-slate-500 font-mono-num">
                {totalFavoriteCount} 项
              </span>
            </div>

            {(() => {
              type FavEntry =
                | { kind: "market"; id: string; item: GlobalMarketItem }
                | { kind: "macro"; id: string; item: (typeof favoriteMacroItems)[number] };
              const flatEntries: FavEntry[] = [
                ...favoriteItems.map((item): FavEntry => ({ kind: "market", id: item.id, item })),
                ...favoriteMacroItems.map((item): FavEntry => ({ kind: "macro", id: item.id, item })),
              ];
              const expandedMktIdx = expandedAssetId
                ? flatEntries.findIndex((e) => e.kind === "market" && e.id === expandedAssetId)
                : -1;
              const expandedMacIdx = expandedMacroId
                ? flatEntries.findIndex((e) => e.kind === "macro" && e.id === expandedMacroId)
                : -1;

              // Pick active expanded entry (prefer whichever is present in favorites)
              const activeIdx = expandedMktIdx >= 0 ? expandedMktIdx : expandedMacIdx;
              const activeEntry = activeIdx >= 0 ? flatEntries[activeIdx] : null;
              const rowEndIdx =
                activeIdx >= 0
                  ? Math.min(flatEntries.length - 1, Math.floor(activeIdx / gridCols) * gridCols + gridCols - 1)
                  : -1;
              const colInRow = activeIdx >= 0 ? activeIdx % gridCols : 0;

              const renderEntry = (entry: FavEntry) =>
                entry.kind === "market" ? renderAssetCard(entry.item) : renderMacroRatioCard(entry.item);

              return (
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5 gap-3">
                  {activeEntry && rowEndIdx >= 0 ? (
                    <>
                      {flatEntries.slice(0, rowEndIdx + 1).map(renderEntry)}
                      {activeEntry.kind === "market"
                        ? renderInlineExpandedCard(activeEntry.item, colInRow, gridCols)
                        : renderMacroExpandedCard(activeEntry.id, colInRow, gridCols)}
                      {flatEntries.slice(rowEndIdx + 1).map(renderEntry)}
                    </>
                  ) : (
                    flatEntries.map(renderEntry)
                  )}
                </div>
              );
            })()}
          </section>
        )
      ) : (
        <div className="space-y-5">
          {visibleGroups.map((group) => {
            const groupItems = (snapshot?.items ?? []).filter((x) => x.group === group.id);
            if (groupItems.length === 0) return null;

            return (
              <section key={group.id} className="space-y-2.5">
                <div className="flex items-baseline justify-between gap-2 px-0.5">
                  <div className="flex items-baseline gap-2">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-200">
                      {group.title}
                    </h3>
                    <span className="text-[11px] text-slate-500">{group.subtitle}</span>
                  </div>
                  <span className="text-[10px] text-slate-600">{groupItems.length} 项</span>
                </div>

                {renderCardGrid(groupItems)}
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}
