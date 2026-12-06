import type { SelectOption } from "../components/ui/Select";
import { patchPersistedRecord, usePersistedRecord } from "../hooks/usePersistedState";
import { isValidIsoDate } from "./date";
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
  rebalanceDrift: number;
  cashYield: number;
  capital: number;
  positionPct: number;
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

export const DEFAULT_BACKTEST_COMMON_PREFS: BacktestCommonPrefs = {
  daysPreset: "365",
  startDate: "",
  endDate: "",
  period: "1h",
  adjust: "forward",
  session: "intraday",
  rebalanceDays: 60,
  rebalanceDrift: 0.02,
  cashYield: 0,
  capital: 100000,
  positionPct: 0.995,
  slippageBps: 2,
  autoSync: true,
};

export const BACKTEST_CASH_YIELD_OPTIONS: SelectOption<string>[] = [
  { value: "0", label: "0.0%（纯现金不计息）" },
  { value: "0.015", label: "1.5%（保守货基）" },
  { value: "0.02", label: "2.0%（货基 / 短债）" },
  { value: "0.025", label: "2.5%（逆回购 / 增强）" },
];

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
  { value: "all", label: "全时段 (含盘前/盘后/夜盘 23h)" },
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
  if (obj.startDate === "" || isValidIsoDate(obj.startDate)) {
    out.startDate = obj.startDate;
  }
  if (obj.endDate === "" || isValidIsoDate(obj.endDate)) {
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
  if (
    typeof obj.rebalanceDrift === "number" &&
    Number.isFinite(obj.rebalanceDrift) &&
    obj.rebalanceDrift >= 0 &&
    obj.rebalanceDrift <= 0.5
  ) {
    out.rebalanceDrift = Math.round(obj.rebalanceDrift * 10000) / 10000;
  }
  if (
    typeof obj.cashYield === "number" &&
    Number.isFinite(obj.cashYield) &&
    obj.cashYield >= 0 &&
    obj.cashYield <= 0.2
  ) {
    out.cashYield = Math.round(obj.cashYield * 10000) / 10000;
  }
  if (typeof obj.capital === "number" && Number.isFinite(obj.capital) && obj.capital >= 1000) {
    out.capital = obj.capital;
  }
  if (
    typeof obj.positionPct === "number" &&
    Number.isFinite(obj.positionPct) &&
    obj.positionPct >= 0.1 &&
    obj.positionPct <= 1.0
  ) {
    out.positionPct = Math.round(obj.positionPct * 10000) / 10000;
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
  const pos = params.get("pos")?.trim();
  if (pos) {
    const n = Number(pos);
    if (Number.isFinite(n)) raw.positionPct = n > 1 && n <= 100 ? n / 100 : n;
  }
  const slippage = params.get("slippage")?.trim();
  if (slippage) raw.slippageBps = Number(slippage);
  const rebalance = params.get("rebalance")?.trim();
  if (rebalance) raw.rebalanceDays = Number(rebalance);
  const drift = params.get("drift")?.trim();
  if (drift) {
    const n = Number(drift);
    if (Number.isFinite(n)) raw.rebalanceDrift = n > 0.5 && n <= 50 ? n / 100 : n;
  }
  const cashYield = params.get("yield")?.trim();
  if (cashYield) raw.cashYield = Number(cashYield);
  return sanitizeStoredPrefs(raw);
}
export function updateBacktestCommonPrefs(patch: StoredBacktestPrefs): void {
  patchPersistedRecord<BacktestCommonPrefs>(BACKTEST_PREFS_STORAGE_KEY, patch, sanitizeStoredPrefs);
}

export function useBacktestCommonPrefs(defaults: BacktestCommonPrefs) {
  return usePersistedRecord<BacktestCommonPrefs>(
    BACKTEST_PREFS_STORAGE_KEY,
    defaults,
    sanitizeStoredPrefs
  );
}
