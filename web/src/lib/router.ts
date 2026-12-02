import { useEffect, useRef, useSyncExternalStore } from "react";
import type { TabId } from "../types/api";

export interface RouteDefinition {
  id: TabId;
  path: string;
  title: string;
  aliases?: string[];
}

/**
 * Single source of truth for Cairn Web workspace routes.
 * Adding a new workspace tab only requires adding an entry here and in App.tsx.
 */
export const ROUTES: readonly RouteDefinition[] = [
  { id: "global", path: "/markets", title: "全球市场行情", aliases: ["/global"] },
  { id: "research", path: "/research", title: "大盘与历史研究" },
  { id: "intel", path: "/intel", title: "资讯与 AI 投研", aliases: ["/news", "/ai"] },
  { id: "backtest", path: "/backtest", title: "单标的回测" },
  { id: "portfolio", path: "/portfolio", title: "多标的组合回测" },
  { id: "compare", path: "/compare", title: "策略与标的横评" },
  { id: "grid", path: "/grid", title: "参数网格寻优" },
  { id: "monitor", path: "/monitor", title: "实时监控看板", aliases: ["/live"] },
  { id: "paper", path: "/paper", title: "实时模拟交易", aliases: ["/paper-trading", "/sim"] },
  { id: "cache", path: "/cache", title: "缓存与配额", aliases: ["/quota"] },
  { id: "ops", path: "/ops", title: "运维中心" },
  { id: "system", path: "/system", title: "连接与体检", aliases: ["/doctor", "/connect"] },
] as const;

export const DEFAULT_TAB: TabId = "global";
export const APP_TITLE_SUFFIX = "Cairn 叠石量化";

const ROUTE_BY_ID = new Map<TabId, RouteDefinition>();
const ROUTE_BY_PATH = new Map<string, RouteDefinition>();

for (const route of ROUTES) {
  ROUTE_BY_ID.set(route.id, route);
  ROUTE_BY_PATH.set(route.path, route);
  for (const alias of route.aliases ?? []) {
    ROUTE_BY_PATH.set(alias, route);
  }
}

export type QueryValue = string | number | boolean | null | undefined;
export type QueryRecord = Record<string, QueryValue>;
export type RouteChangeSource = "init" | "tab-switch" | "deeplink" | "popstate" | "sync";

export interface RouteState {
  tab: TabId;
  path: string;
  /** Leading `?a=1` or empty string `""`. */
  search: string;
  /** Increments on external navigations (`deeplink` / `popstate`) so kept-alive pages re-hydrate. */
  externalSeq: number;
  source: RouteChangeSource;
}

function normalizePathname(rawPath: string): string {
  if (!rawPath || rawPath === "/") return "/";
  const trimmed = rawPath.replace(/\/+$/, "");
  return (trimmed || "/").toLowerCase();
}

export function resolveTabFromPath(pathname: string): {
  route: RouteDefinition;
  canonicalized: boolean;
} {
  const norm = normalizePathname(pathname);
  const direct = ROUTE_BY_PATH.get(norm);
  if (direct) {
    return { route: direct, canonicalized: norm !== direct.path };
  }
  const fallback = ROUTE_BY_ID.get(DEFAULT_TAB)!;
  return { route: fallback, canonicalized: true };
}

export function getRoutePath(tab: TabId): string {
  return ROUTE_BY_ID.get(tab)?.path ?? ROUTE_BY_ID.get(DEFAULT_TAB)!.path;
}

export function getRouteTitle(tab: TabId): string {
  return ROUTE_BY_ID.get(tab)?.title ?? APP_TITLE_SUFFIX;
}

export function serializeQuery(query?: QueryRecord | URLSearchParams | string): string {
  if (!query) return "";
  if (typeof query === "string") {
    const clean = query.startsWith("?") ? query.slice(1) : query;
    return clean ? `?${clean}` : "";
  }
  if (query instanceof URLSearchParams) {
    const str = query.toString();
    return str ? `?${str}` : "";
  }
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null) continue;
    const str = typeof value === "boolean" ? (value ? "1" : "0") : String(value).trim();
    if (!str) continue;
    params.set(key, str);
  }
  const str = params.toString();
  return str ? `?${str}` : "";
}

export function buildRouteHref(tab: TabId, query?: QueryRecord | URLSearchParams | string): string {
  return `${getRoutePath(tab)}${serializeQuery(query)}`;
}

// --- Internal Singleton Router Store (works with React 19 useSyncExternalStore) ---

const listeners = new Set<() => void>();
const tabLastSearch: Partial<Record<TabId, string>> = {};

function readInitialRouteState(): RouteState {
  if (typeof window === "undefined") {
    const def = ROUTE_BY_ID.get(DEFAULT_TAB)!;
    return { tab: def.id, path: def.path, search: "", externalSeq: 0, source: "init" };
  }
  const { route, canonicalized } = resolveTabFromPath(window.location.pathname);
  const search = window.location.search || "";
  if (canonicalized) {
    const nextUrl = `${route.path}${search}${window.location.hash || ""}`;
    try {
      window.history.replaceState(null, "", nextUrl);
    } catch {
      // ignore in restricted environments
    }
  }
  if (search) {
    tabLastSearch[route.id] = search;
  }
  return {
    tab: route.id,
    path: route.path,
    search,
    externalSeq: 0,
    source: "init",
  };
}

let currentState: RouteState = readInitialRouteState();

function emitChange(): void {
  for (const listener of listeners) {
    listener();
  }
}

if (typeof window !== "undefined") {
  window.addEventListener("popstate", () => {
    const { route, canonicalized } = resolveTabFromPath(window.location.pathname);
    const search = window.location.search || "";
    if (canonicalized) {
      try {
        window.history.replaceState(null, "", `${route.path}${search}${window.location.hash || ""}`);
      } catch {
        // ignore
      }
    }
    tabLastSearch[route.id] = search;
    currentState = {
      tab: route.id,
      path: route.path,
      search,
      externalSeq: currentState.externalSeq + 1,
      source: "popstate",
    };
    emitChange();
  });
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot(): RouteState {
  return currentState;
}

export function useRoute(): RouteState {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/**
 * Returns the href for a sidebar tab link, preserving its last-visited query string if kept alive.
 */
export function getTabHref(tab: TabId): string {
  const saved = tabLastSearch[tab];
  return saved ? `${getRoutePath(tab)}${saved}` : getRoutePath(tab);
}

/**
 * Switch to a top-level workspace tab (e.g. from sidebar), restoring its saved query string if any.
 */
export function navigateToTab(tab: TabId, options?: { replace?: boolean }): void {
  const path = getRoutePath(tab);
  const search = tabLastSearch[tab] ?? "";
  const sameUrl = currentState.tab === tab && currentState.search === search;
  if (sameUrl) return;

  const nextUrl = `${path}${search}`;
  if (typeof window !== "undefined") {
    try {
      if (options?.replace) {
        window.history.replaceState(null, "", nextUrl);
      } else {
        window.history.pushState(null, "", nextUrl);
      }
    } catch {
      // ignore
    }
  }
  currentState = {
    tab,
    path,
    search,
    externalSeq: currentState.externalSeq,
    source: "tab-switch",
  };
  emitChange();
}

/**
 * Navigate to a tab with explicit deep-link query parameters (e.g. cross-page jump to Backtest or Research).
 * Always increments `externalSeq` so a kept-alive target page re-hydrates from the new query params.
 */
export function navigateDeepLink(
  tab: TabId,
  query?: QueryRecord | URLSearchParams | string,
  options?: { replace?: boolean }
): void {
  const path = getRoutePath(tab);
  const search = serializeQuery(query);
  tabLastSearch[tab] = search;

  const nextUrl = `${path}${search}`;
  if (typeof window !== "undefined") {
    const currentFull = `${window.location.pathname}${window.location.search}`;
    if (currentFull !== nextUrl) {
      try {
        if (options?.replace) {
          window.history.replaceState(null, "", nextUrl);
        } else {
          window.history.pushState(null, "", nextUrl);
        }
      } catch {
        // ignore
      }
    }
  }

  currentState = {
    tab,
    path,
    search,
    externalSeq: currentState.externalSeq + 1,
    source: "deeplink",
  };
  emitChange();
}

/**
 * Synchronize the active tab's state into the URL query string via `replaceState` (no Back-stack spam).
 */
export function syncTabQuery(tab: TabId, query: QueryRecord | URLSearchParams | string): void {
  const search = serializeQuery(query);
  tabLastSearch[tab] = search;

  if (currentState.tab !== tab) return;
  if (currentState.search === search) return;

  const path = getRoutePath(tab);
  if (typeof window !== "undefined") {
    const hash = window.location.hash || "";
    try {
      window.history.replaceState(null, "", `${path}${search}${hash}`);
    } catch {
      // ignore
    }
  }
  currentState = {
    ...currentState,
    path,
    search,
    source: "sync",
  };
  emitChange();
}

/**
 * Read initial URLSearchParams synchronously during first mount of a tab.
 * Returns empty URLSearchParams if the current URL belongs to a different tab.
 */
export function getInitialTabParams(tab: TabId): URLSearchParams {
  if (currentState.tab !== tab) {
    return new URLSearchParams();
  }
  return new URLSearchParams(currentState.search);
}

/**
 * Coordinate bidirectional URL query sync for a keep-alive workspace page:
 * 1. When an external navigation (`deeplink` / `popstate`) lands on `tab`, calls `onExternalParams`
 *    and skips writing stale local state back to the URL during that render cycle.
 * 2. Otherwise, when `active` is true, syncs `query` into the URL via `replaceState`.
 */
export function useTabQuerySync(
  tab: TabId,
  active: boolean,
  query: QueryRecord,
  onExternalParams?: (params: URLSearchParams, source: "deeplink" | "popstate") => void
): void {
  const route = useRoute();
  const lastHandledExternalSeqRef = useRef<number>(route.externalSeq);
  const onExternalRef = useRef(onExternalParams);
  onExternalRef.current = onExternalParams;

  const serialized = serializeQuery(query);

  useEffect(() => {
    if (!active || route.tab !== tab) return;

    if (
      route.externalSeq !== lastHandledExternalSeqRef.current &&
      (route.source === "deeplink" || route.source === "popstate")
    ) {
      lastHandledExternalSeqRef.current = route.externalSeq;
      onExternalRef.current?.(new URLSearchParams(route.search), route.source);
      return;
    }

    lastHandledExternalSeqRef.current = route.externalSeq;
    syncTabQuery(tab, serialized);
  }, [active, tab, route.tab, route.externalSeq, route.source, route.search, serialized]);
}

/**
 * Update `document.title` based on current route and optional context subtitle (e.g. symbol).
 */
export function setRouteDocumentTitle(tab: TabId, contextLabel?: string | null): void {
  if (typeof document === "undefined") return;
  const pageTitle = getRouteTitle(tab);
  const cleanCtx = contextLabel?.trim();
  document.title = cleanCtx
    ? `${pageTitle} · ${cleanCtx} · ${APP_TITLE_SUFFIX}`
    : `${pageTitle} · ${APP_TITLE_SUFFIX}`;
}

/**
 * Utility for `<a href>` click handlers: intercepts plain left-clicks for SPA navigation,
 * while preserving Cmd+Click / Ctrl+Click / Middle-Click / Shift+Click native browser behavior.
 */
export function isModifiedClick(e: React.MouseEvent): boolean {
  return e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0;
}

/**
 * Small typed helpers for parsing validated query params safely.
 */
export function readEnumParam<T extends string>(
  params: URLSearchParams,
  key: string,
  allowed: readonly T[],
  fallback: T
): T {
  const raw = params.get(key)?.trim();
  if (!raw) return fallback;
  return (allowed as readonly string[]).includes(raw) ? (raw as T) : fallback;
}

export function readNumberParam(
  params: URLSearchParams,
  key: string,
  fallback: number,
  bounds?: { min?: number; max?: number }
): number {
  const raw = params.get(key);
  if (raw === null || raw.trim() === "") return fallback;
  const n = Number(raw);
  if (!Number.isFinite(n)) return fallback;
  if (bounds?.min !== undefined && n < bounds.min) return fallback;
  if (bounds?.max !== undefined && n > bounds.max) return fallback;
  return n;
}

export function readDateParam(params: URLSearchParams, key: string, fallback = ""): string {
  const raw = params.get(key)?.trim() ?? "";
  return /^\d{4}-\d{2}-\d{2}$/.test(raw) ? raw : fallback;
}

export function readPrefixedNumberParams(
  params: URLSearchParams,
  prefix = "p."
): Record<string, number> | undefined {
  const out: Record<string, number> = {};
  let found = false;
  params.forEach((value, key) => {
    if (!key.startsWith(prefix)) return;
    const name = key.slice(prefix.length).trim();
    const num = Number(value);
    if (name && Number.isFinite(num)) {
      out[name] = num;
      found = true;
    }
  });
  return found ? out : undefined;
}
