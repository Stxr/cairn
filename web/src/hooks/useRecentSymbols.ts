import { useCallback, useMemo } from "react";
import { usePersistedState } from "./usePersistedState";

export interface RecentSymbolItem {
  symbol: string;
  name?: string;
}

export const DEFAULT_MAX_RECENT_SYMBOLS = 5;

const EMPTY_LIST: RecentSymbolItem[] = [];

function makeSanitizer(maxItems: number) {
  return (raw: unknown): RecentSymbolItem[] | undefined => {
    if (!Array.isArray(raw)) return undefined;
    const out: RecentSymbolItem[] = [];
    const seen = new Set<string>();
    for (const entry of raw) {
      let sym = "";
      let name = "";
      if (typeof entry === "string") {
        sym = entry.trim().toUpperCase();
      } else if (entry && typeof entry === "object") {
        const rec = entry as Record<string, unknown>;
        if (typeof rec.symbol === "string") {
          sym = rec.symbol.trim().toUpperCase();
        }
        if (typeof rec.name === "string") {
          name = rec.name.trim();
        }
      }
      if (!sym || seen.has(sym)) continue;
      seen.add(sym);
      out.push(name ? { symbol: sym, name } : { symbol: sym });
      if (out.length >= maxItems) break;
    }
    return out;
  };
}

/**
 * Persisted MRU (most-recently-used) symbol history stored in `localStorage`,
 * deduplicated and capped at `maxItems` (default 5).
 */
export function useRecentSymbols(storageKey: string, maxItems = DEFAULT_MAX_RECENT_SYMBOLS) {
  const sanitize = useMemo(() => makeSanitizer(maxItems), [maxItems]);
  const [items, setItems] = usePersistedState<RecentSymbolItem[]>(
    storageKey,
    EMPTY_LIST,
    sanitize
  );

  const record = useCallback(
    (rawSymbol: string, rawName?: string) => {
      const sym = rawSymbol.trim().toUpperCase();
      if (!sym) return;
      const cleanName = rawName?.trim() || "";
      setItems((prev) => {
        const existing = prev.find((x) => x.symbol === sym);
        const resolvedName = cleanName || existing?.name || "";
        const nextEntry: RecentSymbolItem = resolvedName
          ? { symbol: sym, name: resolvedName }
          : { symbol: sym };
        const rest = prev.filter((x) => x.symbol !== sym);
        return [nextEntry, ...rest].slice(0, maxItems);
      });
    },
    [setItems, maxItems]
  );

  const remove = useCallback(
    (rawSymbol: string) => {
      const sym = rawSymbol.trim().toUpperCase();
      if (!sym) return;
      setItems((prev) => prev.filter((x) => x.symbol !== sym));
    },
    [setItems]
  );

  const clear = useCallback(() => {
    setItems(EMPTY_LIST);
  }, [setItems]);

  return {
    items,
    record,
    remove,
    clear,
  };
}
