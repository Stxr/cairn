import { useCallback, useMemo } from "react";
import { useLocalStorageState } from "ahooks";

const AHOOKS_SYNC_STORAGE_EVENT = "AHOOKS_SYNC_STORAGE_EVENT_NAME";
const EMPTY_RECORD: Record<string, never> = {};

function noopError(): void {
  // Ignore localStorage quota / privacy-mode errors silently
}

function parseJsonSafe(raw: string | null): unknown {
  if (!raw) return undefined;
  try {
    return JSON.parse(raw);
  } catch {
    return undefined;
  }
}

/**
 * Persisted primitive/value state built on `ahooks`'s `useLocalStorageState`
 * (`listenStorageChange: true` for instant same-tab & cross-tab synchronization)
 * with optional runtime schema sanitization.
 */
export function usePersistedState<T>(
  key: string,
  defaultValue: T,
  sanitize?: (raw: unknown) => T | undefined
): [T, (next: T | ((prev: T) => T)) => void] {
  const deserializer = useCallback(
    (raw: string): T => {
      const parsed = parseJsonSafe(raw);
      if (parsed === undefined) return defaultValue;
      if (!sanitize) return parsed as T;
      const clean = sanitize(parsed);
      return clean === undefined ? defaultValue : clean;
    },
    [defaultValue, sanitize]
  );

  const [stored, setStored] = useLocalStorageState<T>(key, {
    defaultValue,
    listenStorageChange: true,
    deserializer,
    onError: noopError,
  });

  const value = stored === undefined ? defaultValue : stored;

  const setValue = useCallback(
    (next: T | ((prev: T) => T)) => {
      setStored((prev) => {
        const base = prev === undefined ? defaultValue : prev;
        const resolved =
          typeof next === "function" ? (next as (prev: T) => T)(base) : next;
        if (!sanitize) return resolved;
        const clean = sanitize(resolved);
        return clean === undefined ? base : clean;
      });
    },
    [setStored, defaultValue, sanitize]
  );

  return [value, setValue];
}

function shallowFieldEqual(a: unknown, b: unknown): boolean {
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((v, idx) => Object.is(v, b[idx]));
  }
  return Object.is(a, b);
}

/**
 * Patch a persisted record imperatively and broadcast `ahooks`'s same-tab storage sync event.
 */
export function patchPersistedRecord<T extends object>(
  key: string,
  patch: Partial<T>,
  sanitize: (raw: unknown) => Partial<T>
): void {
  if (typeof window === "undefined") return;
  const cleanPatch = sanitize(patch);
  const keys = Object.keys(cleanPatch) as (keyof T)[];
  if (keys.length === 0) return;

  try {
    const oldValue = window.localStorage.getItem(key);
    const parsed = parseJsonSafe(oldValue);
    const current: Partial<T> = parsed === undefined ? {} : sanitize(parsed);
    const changed = keys.some((k) => !shallowFieldEqual(current[k], cleanPatch[k]));
    if (!changed) return;

    const merged: Partial<T> = { ...current, ...cleanPatch };
    const newValue = JSON.stringify(merged);
    window.localStorage.setItem(key, newValue);
    window.dispatchEvent(
      new CustomEvent(AHOOKS_SYNC_STORAGE_EVENT, {
        detail: {
          key,
          newValue,
          oldValue,
          storageArea: window.localStorage,
        },
      })
    );
  } catch {
    // ignore storage quota / privacy mode errors
  }
}

/**
 * Persisted structured preference record built on `ahooks`'s `useLocalStorageState`.
 * Stores only sanitized partial overrides so multiple pages sharing a storage key
 * keep their own fallback defaults while syncing every user override instantaneously.
 */
export function usePersistedRecord<T extends object>(
  key: string,
  defaults: T,
  sanitize: (raw: unknown) => Partial<T>
) {
  const deserializer = useCallback(
    (raw: string): Partial<T> => {
      const parsed = parseJsonSafe(raw);
      return parsed === undefined ? (EMPTY_RECORD as Partial<T>) : sanitize(parsed);
    },
    [sanitize]
  );

  const [storedRaw, setStoredRaw] = useLocalStorageState<Partial<T>>(key, {
    defaultValue: EMPTY_RECORD as Partial<T>,
    listenStorageChange: true,
    deserializer,
    onError: noopError,
  });

  const stored = storedRaw ?? (EMPTY_RECORD as Partial<T>);

  const prefs = useMemo<T>(
    () => ({
      ...defaults,
      ...stored,
    }),
    [defaults, stored]
  );

  const updatePrefs = useCallback(
    (patch: Partial<T>) => {
      const cleanPatch = sanitize(patch);
      const keys = Object.keys(cleanPatch) as (keyof T)[];
      if (keys.length === 0) return;

      setStoredRaw((prev) => {
        const base: Partial<T> = prev ?? {};
        const changed = keys.some((k) => !shallowFieldEqual(base[k], cleanPatch[k]));
        if (!changed) return base;
        return { ...base, ...cleanPatch };
      });
    },
    [sanitize, setStoredRaw]
  );

  const setPref = useCallback(
    <K extends keyof T>(field: K, value: T[K]) => {
      updatePrefs({ [field]: value } as unknown as Partial<T>);
    },
    [updatePrefs]
  );

  return { prefs, stored, setPref, updatePrefs };
}
