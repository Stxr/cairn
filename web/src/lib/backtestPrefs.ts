import { useCallback, useMemo, useSyncExternalStore } from "react";
import type { SelectOption } from "../components/ui/Select";
import type { AdjustMode, Period, StrategyMeta, TradeSessionFilter } from "../types/api";

export const BACKTEST_PREFS_STORAGE_KEY = "cairn.backtest.common_prefs.v1";

export interface BacktestCommonPrefs {
  daysPreset: string;
  startDate: string;
  endDate: string;
  period: Period;
  adjust: AdjustMode;
  session: TradeSessionFilter;
  rebalanceDays: number;
  cashYield: number;
  capital: number;
  slippageBps: number;
  autoSync: boolean;
}

export type StoredBacktestPrefs = Partial<BacktestCommonPrefs>;

const VALID_PERIODS = new Set<Period>(["1m", "5m", "15m", "30m", "1h", "day", "week", "month"]);
const VALID_ADJUSTS = new Set<AdjustMode>(["forward", "none"]);
const VALID_SESSIONS = new Set<TradeSessionFilter>(["intraday", "all"]);
const VALID_DAYS_PRESETS = new Set<string>([
  "all",
  "7",
  "15",
  "30",
  "90",
  "365",
  "1095",
  "1460",
  "1825",
  "2920",
  "3650",
  "custom",
]);
const VALID_REBALANCE_DAYS = new Set<number>([0, 20, 60, 120]);
const VALID_CASH_YIELDS = new Set<number>([0, 0.015, 0.02]);
const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

const PERIOD_DISPLAY_LABELS: Record<Period, string> = {
  "1m": "1m",
  "5m": "5m",
  "15m": "15m",
  "30m": "30m",
  "1h": "1h",
  day: "day (日线)",
  week: "week (周线)",
  month: "month (月线)",
};

export const BACKTEST_PERIOD_OPTIONS: SelectOption<Period>[] = (
  ["1m", "5m", "15m", "30m", "1h", "day", "week", "month"] as Period[]
).map((p) => ({ value: p, label: p }));

export const BACKTEST_ADJUST_OPTIONS: SelectOption<AdjustMode>[] = [
  { value: "forward", label: "动态前复权" },
  { value: "none", label: "原始不复权" },
];

export const BACKTEST_SESSION_OPTIONS: SelectOption<TradeSessionFilter>[] = [
  { value: "intraday", label: "常规盘 (Intraday)" },
  { value: "all", label: "全时段 (含盘前盘后)" },
];

export function buildDefaultStrategyParams(
  strategies: StrategyMeta[],
  strategyType: string,
  overrides?: Record<string, number>
): Record<string, number> {
  const meta = strategies.find((s) => s.type === strategyType);
  if (!meta) return overrides ? { ...overrides } : {};
  const next: Record<string, number> = {};
  for (const spec of meta.params) {
    next[spec.name] =
      overrides && overrides[spec.name] !== undefined ? overrides[spec.name] : spec.default;
  }
  return next;
}

export function buildBacktestDaysOptions(allLabel: string): SelectOption<string>[] {
  return [
    { value: "all", label: allLabel },
    { value: "7", label: "最近 7 天" },
    { value: "15", label: "最近 15 天" },
    { value: "30", label: "最近 30 天" },
    { value: "90", label: "最近 90 天" },
    { value: "365", label: "最近 1 年", hint: "365 天" },
    { value: "1095", label: "最近 3 年", hint: "1095 天" },
    { value: "1460", label: "近 4 年（国家队时代）", hint: "1460 天" },
    { value: "1825", label: "最近 5 年", hint: "1825 天" },
    { value: "2920", label: "最近 8 年", hint: "2920 天" },
    { value: "3650", label: "最近 10 年", hint: "3650 天" },
    { value: "custom", label: "自定义起止日期" },
  ];
}

export function ensurePeriodOption(
  options: SelectOption<Period>[],
  period: Period
): SelectOption<Period>[] {
  if (options.some((opt) => opt.value === period)) return options;
  return [...options, { value: period, label: PERIOD_DISPLAY_LABELS[period] ?? period }];
}

function sanitizeStoredPrefs(raw: unknown): StoredBacktestPrefs {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: StoredBacktestPrefs = {};

  if (typeof obj.daysPreset === "string" && VALID_DAYS_PRESETS.has(obj.daysPreset)) {
    out.daysPreset = obj.daysPreset;
  }
  if (typeof obj.startDate === "string" && (obj.startDate === "" || ISO_DATE_RE.test(obj.startDate))) {
    out.startDate = obj.startDate;
  }
  if (typeof obj.endDate === "string" && (obj.endDate === "" || ISO_DATE_RE.test(obj.endDate))) {
    out.endDate = obj.endDate;
  }
  if (typeof obj.period === "string" && VALID_PERIODS.has(obj.period as Period)) {
    out.period = obj.period as Period;
  }
  if (typeof obj.adjust === "string" && VALID_ADJUSTS.has(obj.adjust as AdjustMode)) {
    out.adjust = obj.adjust as AdjustMode;
  }
  if (typeof obj.session === "string" && VALID_SESSIONS.has(obj.session as TradeSessionFilter)) {
    out.session = obj.session as TradeSessionFilter;
  }
  if (typeof obj.rebalanceDays === "number" && VALID_REBALANCE_DAYS.has(obj.rebalanceDays)) {
    out.rebalanceDays = obj.rebalanceDays;
  }
  if (typeof obj.cashYield === "number" && VALID_CASH_YIELDS.has(obj.cashYield)) {
    out.cashYield = obj.cashYield;
  }
  if (typeof obj.capital === "number" && Number.isFinite(obj.capital) && obj.capital >= 1000) {
    out.capital = obj.capital;
  }
  if (
    typeof obj.slippageBps === "number" &&
    Number.isFinite(obj.slippageBps) &&
    obj.slippageBps >= 0 &&
    obj.slippageBps <= 500
  ) {
    out.slippageBps = obj.slippageBps;
  }
  if (typeof obj.autoSync === "boolean") {
    out.autoSync = obj.autoSync;
  }

  return out;
}

/**
 * Extract validated BacktestCommonPrefs overrides from URL query parameters.
 * Explicit URL params take precedence over persisted localStorage prefs when opening a shared link.
 */
export function extractBacktestPrefsFromQuery(params: URLSearchParams): StoredBacktestPrefs {
  const raw: Record<string, unknown> = {};
  const period = params.get("period")?.trim();
  if (period) raw.period = period;
  const days = params.get("days")?.trim();
  if (days) raw.daysPreset = days;
  const start = params.get("start")?.trim();
  if (start) raw.startDate = start;
  const end = params.get("end")?.trim();
  if (end) raw.endDate = end;
  const adjust = params.get("adjust")?.trim();
  if (adjust) raw.adjust = adjust;
  const session = params.get("session")?.trim();
  if (session) raw.session = session;
  const capital = params.get("capital")?.trim();
  if (capital) raw.capital = Number(capital);
  const slippage = params.get("slippage")?.trim();
  if (slippage) raw.slippageBps = Number(slippage);
  const rebalance = params.get("rebalance")?.trim();
  if (rebalance) raw.rebalanceDays = Number(rebalance);
  const cashYield = params.get("yield")?.trim();
  if (cashYield) raw.cashYield = Number(cashYield);
  return sanitizeStoredPrefs(raw);
}

function readStoredPrefs(): StoredBacktestPrefs {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(BACKTEST_PREFS_STORAGE_KEY);
    if (!raw) return {};
    return sanitizeStoredPrefs(JSON.parse(raw));
  } catch {
    return {};
  }
}

const EMPTY_PREFS: StoredBacktestPrefs = {};
let cachedSnapshot: StoredBacktestPrefs = readStoredPrefs();
const listeners = new Set<() => void>();

function notifyListeners(): void {
  for (const listener of listeners) {
    listener();
  }
}

function handleStorageEvent(event: StorageEvent): void {
  if (event.key !== null && event.key !== BACKTEST_PREFS_STORAGE_KEY) return;
  cachedSnapshot = readStoredPrefs();
  notifyListeners();
}

function subscribe(listener: () => void): () => void {
  if (listeners.size === 0 && typeof window !== "undefined") {
    window.addEventListener("storage", handleStorageEvent);
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && typeof window !== "undefined") {
      window.removeEventListener("storage", handleStorageEvent);
    }
  };
}

function getSnapshot(): StoredBacktestPrefs {
  return cachedSnapshot;
}

export function updateBacktestCommonPrefs(patch: StoredBacktestPrefs): void {
  const cleanPatch = sanitizeStoredPrefs(patch);
  const keys = Object.keys(cleanPatch) as (keyof BacktestCommonPrefs)[];
  if (keys.length === 0) return;

  let changed = false;
  for (const key of keys) {
    if (!Object.is(cachedSnapshot[key], cleanPatch[key])) {
      changed = true;
      break;
    }
  }
  if (!changed) return;

  cachedSnapshot = { ...cachedSnapshot, ...cleanPatch };
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(BACKTEST_PREFS_STORAGE_KEY, JSON.stringify(cachedSnapshot));
    } catch {
      // ignore quota / privacy mode storage errors
    }
  }
  notifyListeners();
}

export function useBacktestCommonPrefs(defaults: BacktestCommonPrefs) {
  const stored = useSyncExternalStore(subscribe, getSnapshot, () => EMPTY_PREFS);

  const prefs = useMemo<BacktestCommonPrefs>(
    () => ({
      ...defaults,
      ...stored,
    }),
    [defaults, stored]
  );

  const setPref = useCallback(
    <K extends keyof BacktestCommonPrefs>(key: K, value: BacktestCommonPrefs[K]) => {
      updateBacktestCommonPrefs({ [key]: value });
    },
    []
  );

  const updatePrefs = useCallback((patch: StoredBacktestPrefs) => {
    updateBacktestCommonPrefs(patch);
  }, []);

  return { prefs, stored, setPref, updatePrefs };
}
