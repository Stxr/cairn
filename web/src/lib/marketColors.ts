/**
 * Canonical Chinese market color convention (红涨绿跌 — Red Up / Green Down).
 *
 * Scope: ALL market prices, K-line candles/volume/histograms, returns, PnL, alpha,
 * drawdowns, BUY/SELL trade sides, and bullish/bearish market sentiment.
 *
 * Non-scope: Operational/system status (online/connected/healthy/success = emerald,
 * error/disconnected/alert/delete = rose) stays in system-status semantic colors.
 */

export const MARKET_UP_HEX = "#f43f5e";
export const MARKET_UP_LIGHT_HEX = "#fb7185";
export const MARKET_DOWN_HEX = "#10b981";
export const MARKET_DOWN_LIGHT_HEX = "#34d399";

export const MARKET_UP_VOLUME_RGBA = "rgba(244, 63, 94, 0.42)";
export const MARKET_DOWN_VOLUME_RGBA = "rgba(16, 185, 129, 0.42)";

export const MARKET_UP_HIST_RGBA = "rgba(244, 63, 94, 0.72)";
export const MARKET_DOWN_HIST_RGBA = "rgba(16, 185, 129, 0.72)";

export const MARKET_DRAWDOWN_AREA_TOP = "rgba(16, 185, 129, 0.06)";
export const MARKET_DRAWDOWN_AREA_BOTTOM = "rgba(16, 185, 129, 0.35)";

export const MARKET_UP_TEXT = "text-rose-400";
export const MARKET_DOWN_TEXT = "text-emerald-400";
export const MARKET_UP_SOFT_TEXT = "text-rose-300";
export const MARKET_DOWN_SOFT_TEXT = "text-emerald-300";

export const MARKET_UP_BADGE = "bg-rose-500/15 text-rose-300 border-rose-500/35";
export const MARKET_DOWN_BADGE = "bg-emerald-500/15 text-emerald-300 border-emerald-500/35";

export function marketValueColorHex(value: number): string {
  return value >= 0 ? MARKET_UP_HEX : MARKET_DOWN_HEX;
}

export function marketTextClass(value: number): string {
  return value >= 0 ? MARKET_UP_TEXT : MARKET_DOWN_TEXT;
}

export function marketSoftTextClass(value: number): string {
  return value >= 0 ? MARKET_UP_SOFT_TEXT : MARKET_DOWN_SOFT_TEXT;
}

export function marketSideHex(side: string): string {
  return side.toUpperCase() === "BUY" ? MARKET_UP_HEX : MARKET_DOWN_HEX;
}

export function marketSideBadgeClass(side: string): string {
  return side.toUpperCase() === "BUY" ? MARKET_UP_BADGE : MARKET_DOWN_BADGE;
}
