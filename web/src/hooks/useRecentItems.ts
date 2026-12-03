import { useCallback, useMemo } from "react";
import { usePersistedState } from "./usePersistedState";

export interface RecentHistoryItem {
  value: string;
  label?: string;
  sublabel?: string;
}

export const DEFAULT_MAX_RECENT_ITEMS = 5;

const EMPTY_LIST: RecentHistoryItem[] = [];

function makeSanitizer(
  maxItems: number,
  normalizeValue?: (raw: string) => string
) {
  const norm = normalizeValue ?? ((v: string) => v.trim());
  return (raw: unknown): RecentHistoryItem[] | undefined => {
    if (!Array.isArray(raw)) return undefined;
    const out: RecentHistoryItem[] = [];
    const seen = new Set<string>();
    for (const entry of raw) {
      let value = "";
      let label = "";
      let sublabel = "";
      if (typeof entry === "string") {
        value = norm(entry);
      } else if (entry && typeof entry === "object") {
        const rec = entry as Record<string, unknown>;
        if (typeof rec.value === "string") {
          value = norm(rec.value);
        } else if (typeof rec.symbol === "string") {
          // Seamless backward compatibility with legacy RecentSymbolItem storage
          value = norm(rec.symbol);
        }
        if (typeof rec.label === "string") {
          label = rec.label.trim();
        } else if (typeof rec.name === "string") {
          label = rec.name.trim();
        }
        if (typeof rec.sublabel === "string") {
          sublabel = rec.sublabel.trim();
        }
      }
      if (!value || seen.has(value)) continue;
      seen.add(value);
      const next: RecentHistoryItem = { value };
      if (label) next.label = label;
      if (sublabel) next.sublabel = sublabel;
      out.push(next);
      if (out.length >= maxItems) break;
    }
    return out;
  };
}

/**
 * Generic persisted MRU (most-recently-used) history stored in `localStorage`,
 * deduplicated and capped at `maxItems` (default 5).
 */
export function useRecentItems(
  storageKey: string | undefined,
  maxItems = DEFAULT_MAX_RECENT_ITEMS,
  normalizeValue?: (raw: string) => string
) {
  const norm = useMemo(
    () => normalizeValue ?? ((v: string) => v.trim()),
    [normalizeValue]
  );
  const sanitize = useMemo(
    () => makeSanitizer(maxItems, norm),
    [maxItems, norm]
  );
  const effectiveKey = storageKey || "__cairn_recent_noop__";
  const [storedItems, setStoredItems] = usePersistedState<RecentHistoryItem[]>(
    effectiveKey,
    EMPTY_LIST,
    sanitize
  );

  const items = storageKey ? storedItems : EMPTY_LIST;

  const record = useCallback(
    (rawValue: string, rawLabel?: string, rawSublabel?: string) => {
      if (!storageKey) return;
      const val = norm(rawValue);
      if (!val) return;
      const cleanLabel = rawLabel?.trim() || "";
      const cleanSub = rawSublabel?.trim() || "";
      setStoredItems((prev) => {
        const existing = prev.find((x) => x.value === val);
        const resolvedLabel = cleanLabel || existing?.label || "";
        const resolvedSub = cleanSub || existing?.sublabel || "";
        const nextEntry: RecentHistoryItem = { value: val };
        if (resolvedLabel) nextEntry.label = resolvedLabel;
        if (resolvedSub) nextEntry.sublabel = resolvedSub;
        const rest = prev.filter((x) => x.value !== val);
        return [nextEntry, ...rest].slice(0, maxItems);
      });
    },
    [storageKey, norm, setStoredItems, maxItems]
  );

  const remove = useCallback(
    (rawValue: string) => {
      if (!storageKey) return;
      const val = norm(rawValue);
      if (!val) return;
      setStoredItems((prev) => prev.filter((x) => x.value !== val));
    },
    [storageKey, norm, setStoredItems]
  );

  const clear = useCallback(() => {
    if (!storageKey) return;
    setStoredItems(EMPTY_LIST);
  }, [storageKey, setStoredItems]);

  return {
    items,
    record,
    remove,
    clear,
  };
}
