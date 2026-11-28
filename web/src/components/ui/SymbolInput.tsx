import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Database, Loader2, RefreshCw, Search, X } from "lucide-react";
import { api, marketBadgeStyle } from "../../lib/api";
import { toast } from "./Toast";
import type { SymbolSearchItem } from "../../types/api";

interface DropdownPosition {
  top: number;
  left: number;
  width: number;
  openUpward: boolean;
  maxHeight: number;
}

function useDropdownPosition(
  anchorRef: React.RefObject<HTMLElement | null>,
  open: boolean,
  minWidth = 280
): DropdownPosition | null {
  const [pos, setPos] = useState<DropdownPosition | null>(null);

  const compute = () => {
    const el = anchorRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const viewportH = window.innerHeight;
    const viewportW = window.innerWidth;
    const spaceBelow = viewportH - rect.bottom - 12;
    const spaceAbove = rect.top - 12;
    const desiredH = 300;
    const openUpward = spaceBelow < 210 && spaceAbove > spaceBelow;
    const maxHeight = Math.max(150, Math.min(desiredH, openUpward ? spaceAbove : spaceBelow));
    const width = Math.max(rect.width, minWidth);
    let left = rect.left;
    if (left + width > viewportW - 8) {
      left = Math.max(8, viewportW - width - 8);
    }
    setPos({
      top: openUpward ? rect.top - 6 : rect.bottom + 6,
      left,
      width,
      openUpward,
      maxHeight,
    });
  };

  useLayoutEffect(() => {
    if (!open) return;
    compute();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onResize = () => compute();
    const onScroll = () => compute();
    window.addEventListener("resize", onResize);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [open]);

  return pos;
}

function useSymbolSearch(open: boolean, query: string) {
  const [items, setItems] = useState<SymbolSearchItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [catalogTotal, setCatalogTotal] = useState<number | null>(null);
  const seqRef = useRef(0);

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    const delay = trimmed.length === 0 ? 0 : 140;
    const currentSeq = ++seqRef.current;

    const timer = window.setTimeout(async () => {
      setLoading(true);
      try {
        const res = await api.searchSymbols({ q: trimmed, limit: 15, allowOnline: true });
        if (seqRef.current === currentSeq) {
          setItems(res.items);
          setCatalogTotal(res.catalog_total);
        }
      } catch {
        if (seqRef.current === currentSeq) {
          setItems([]);
        }
      } finally {
        if (seqRef.current === currentSeq) {
          setLoading(false);
        }
      }
    }, delay);

    return () => window.clearTimeout(timer);
  }, [open, query]);

  return { items, loading, catalogTotal, setCatalogTotal };
}

interface AutocompleteMenuProps {
  menuRef: React.RefObject<HTMLDivElement | null>;
  listboxId: string;
  pos: DropdownPosition | null;
  items: SymbolSearchItem[];
  loading: boolean;
  query: string;
  activeIdx: number;
  catalogTotal: number | null;
  syncingCatalog: boolean;
  onHoverIdx: (idx: number) => void;
  onPick: (item: SymbolSearchItem) => void;
  onSyncCatalog: () => void;
}

function AutocompleteMenu({
  menuRef,
  listboxId,
  pos,
  items,
  loading,
  query,
  activeIdx,
  catalogTotal,
  syncingCatalog,
  onHoverIdx,
  onPick,
  onSyncCatalog,
}: AutocompleteMenuProps) {
  if (!pos) return null;

  return createPortal(
    <div
      ref={menuRef}
      id={listboxId}
      role="listbox"
      style={{
        position: "fixed",
        top: pos.openUpward ? undefined : pos.top,
        bottom: pos.openUpward ? window.innerHeight - pos.top : undefined,
        left: pos.left,
        width: pos.width,
        maxWidth: "calc(100vw - 16px)",
        maxHeight: pos.maxHeight,
        zIndex: 9999,
      }}
      className="flex flex-col overflow-hidden rounded-xl border border-slate-700/80 bg-[#0d1526]/98 backdrop-blur-xl shadow-2xl shadow-black/70 ring-1 ring-cyan-400/10"
    >
      <div className="overflow-y-auto p-1 flex-1">
        {loading && items.length === 0 ? (
          <div className="flex items-center justify-center gap-2 py-5 text-xs text-slate-400">
            <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />
            <span>检索三地标的中...</span>
          </div>
        ) : items.length === 0 ? (
          <div className="py-5 px-3 text-center text-xs text-slate-500">
            {query.trim()
              ? `未匹配到「${query.trim()}」，可直接输入完整代码（如 601138.SH / AMD.US）`
              : "输入代码、中文名或英文简称搜索（如 工业富联 / 中际旭创 / AMD）"}
          </div>
        ) : (
          items.map((item, idx) => {
            const isActive = idx === activeIdx;
            return (
              <button
                key={item.symbol}
                type="button"
                role="option"
                aria-selected={isActive}
                data-option-idx={idx}
                onMouseEnter={() => onHoverIdx(idx)}
                onMouseDown={(e) => {
                  // Prevent input blur before selection completes
                  e.preventDefault();
                }}
                onClick={() => onPick(item)}
                className={`flex w-full items-center justify-between gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs transition cursor-pointer ${
                  isActive
                    ? "bg-cyan-500/15 text-slate-100"
                    : "text-slate-200 hover:bg-slate-800/80"
                }`}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className={`shrink-0 px-1.5 py-0.5 rounded border text-[10px] font-mono-num ${marketBadgeStyle(
                      item.market
                    )}`}
                  >
                    {item.market}
                  </span>
                  <span className="font-mono-num font-semibold text-slate-100 shrink-0">
                    {item.symbol}
                  </span>
                  {item.name && (
                    <span className="text-slate-400 truncate font-sans">{item.name}</span>
                  )}
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  {item.cached && (
                    <span className="px-1.5 py-0.5 rounded bg-emerald-500/12 text-emerald-300 border border-emerald-500/25 text-[10px]">
                      已缓存
                    </span>
                  )}
                  {!item.cached && item.in_universe && (
                    <span className="px-1.5 py-0.5 rounded bg-cyan-500/10 text-cyan-300 border border-cyan-500/25 text-[10px]">
                      观察池
                    </span>
                  )}
                  {item.asset_type === "ETF" && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-400 text-[10px] font-mono-num">
                      ETF
                    </span>
                  )}
                  {item.asset_type === "INDEX" && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-400 text-[10px]">
                      指数
                    </span>
                  )}
                </div>
              </button>
            );
          })
        )}
      </div>

      {/* Footer status & one-click full catalog sync */}
      <div className="flex items-center justify-between gap-2 border-t border-slate-800/80 bg-slate-950/70 px-2.5 py-1.5 text-[10px] text-slate-500">
        <span className="inline-flex items-center gap-1 truncate">
          <Database className="w-3 h-3 text-slate-500 shrink-0" />
          {catalogTotal !== null && catalogTotal > 0 ? (
            <span>本地已索引 {catalogTotal.toLocaleString()} 只三地标的</span>
          ) : (
            <span>支持在线联想 · 建议同步全市场本地目录</span>
          )}
        </span>
        <button
          type="button"
          disabled={syncingCatalog}
          onMouseDown={(e) => e.preventDefault()}
          onClick={onSyncCatalog}
          className="inline-flex items-center gap-1 shrink-0 text-cyan-400 hover:text-cyan-300 disabled:opacity-50 cursor-pointer"
          title="同步 A 股 / 港股 / 美股全市场名称目录到本地 SQLite（零 Longbridge 配额）"
        >
          <RefreshCw className={`w-2.5 h-2.5 ${syncingCatalog ? "animate-spin" : ""}`} />
          {syncingCatalog ? "同步中..." : catalogTotal && catalogTotal > 0 ? "更新目录" : "一键同步目录"}
        </button>
      </div>
    </div>,
    document.body
  );
}

/* ============================================================================
 * Single-Symbol Autocomplete Input
 * Displays `600519.SH  贵州茅台` cleanly (code + muted grey name, no badge/arrow)
 * and opens a custom dark autocomplete menu supporting code / Chinese / English / pinyin.
 * ========================================================================== */

interface SymbolInputProps {
  value: string;
  symbolName?: string;
  onChange: (symbol: string) => void;
  onSelectItem?: (item: SymbolSearchItem) => void;
  onCatalogSynced?: () => void;
  placeholder?: string;
  className?: string;
  inputClassName?: string;
}

export function SymbolInput({
  value,
  symbolName,
  onChange,
  onSelectItem,
  onCatalogSynced,
  placeholder = "输入代码或名称，如 工业富联 / AMD / 700.HK",
  className = "",
  inputClassName = "",
}: SymbolInputProps) {
  const [focused, setFocused] = useState(false);
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(value);
  const [activeIdx, setActiveIdx] = useState(0);
  const [syncingCatalog, setSyncingCatalog] = useState(false);
  const [localName, setLocalName] = useState<string>("");

  const containerRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const listboxId = useId();

  useEffect(() => {
    if (!focused) {
      setDraft(value);
    }
  }, [value, focused]);

  // Clear local override when value switches externally
  useEffect(() => {
    setLocalName("");
  }, [value]);

  const resolvedName = symbolName || localName;
  const searchQuery = focused ? draft : "";
  const { items, loading, catalogTotal, setCatalogTotal } = useSymbolSearch(open, searchQuery);
  const pos = useDropdownPosition(containerRef, open, 300);

  useEffect(() => {
    setActiveIdx(0);
  }, [items.length, searchQuery]);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (containerRef.current?.contains(target) || menuRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
      setFocused(false);
    };
    document.addEventListener("mousedown", handlePointerDown);
    return () => document.removeEventListener("mousedown", handlePointerDown);
  }, [open]);

  const handlePick = (item: SymbolSearchItem) => {
    onChange(item.symbol);
    setDraft(item.symbol);
    setLocalName(item.name);
    onSelectItem?.(item);
    setOpen(false);
    setFocused(false);
    inputRef.current?.blur();
  };

  const handleSyncCatalog = async () => {
    setSyncingCatalog(true);
    try {
      const res = await api.syncCatalog();
      setCatalogTotal(res.total_catalog_size);
      const parts = Object.entries(res.by_market)
        .map(([k, v]) => `${k} ${v.toLocaleString()}`)
        .join(" · ");
      toast.success(`三地证券目录已同步（共 ${res.total_catalog_size.toLocaleString()} 只）`, {
        description: parts,
      });
      onCatalogSynced?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSyncingCatalog(false);
    }
  };

  const showCleanDisplay = !focused && Boolean(value.trim());

  return (
    <div ref={containerRef} className={`relative ${className}`}>
      {showCleanDisplay ? (
        <button
          type="button"
          onClick={() => {
            setDraft("");
            setFocused(true);
            setOpen(true);
            window.requestAnimationFrame(() => inputRef.current?.focus());
          }}
          className={`w-full flex items-center gap-2 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-left hover:border-slate-600/90 transition cursor-text ${inputClassName}`}
        >
          <span className="font-mono-num font-medium text-slate-100 shrink-0">{value}</span>
          {resolvedName && (
            <span className="text-slate-400/80 font-sans truncate">{resolvedName}</span>
          )}
        </button>
      ) : (
        <div className="relative">
          <input
            ref={inputRef}
            type="text"
            role="combobox"
            aria-expanded={open}
            aria-controls={open ? listboxId : undefined}
            aria-autocomplete="list"
            value={draft}
            placeholder={value ? `${value}${resolvedName ? ` ${resolvedName}` : ""} · 输入代码或名称搜索` : placeholder}
            onFocus={() => {
              setFocused(true);
              setOpen(true);
            }}
            onBlur={() => {
              // Commit raw symbol code if user typed a valid symbol like 601138.SH directly
              const trimmed = draft.trim().toUpperCase();
              if (trimmed && trimmed.includes(".")) {
                onChange(trimmed);
              }
              setFocused(false);
              setOpen(false);
            }}
            onChange={(e) => {
              const next = e.target.value;
              setDraft(next);
              if (!open) setOpen(true);
              // Only live-propagate if it already looks like a full ticker with suffix
              const upper = next.trim().toUpperCase();
              if (upper.includes(".")) {
                onChange(upper);
              }
            }}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown") {
                e.preventDefault();
                setOpen(true);
                setActiveIdx((prev) => (prev + 1) % Math.max(items.length, 1));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setOpen(true);
                setActiveIdx((prev) => (prev - 1 + Math.max(items.length, 1)) % Math.max(items.length, 1));
              } else if (e.key === "Enter") {
                if (open && items[activeIdx]) {
                  e.preventDefault();
                  handlePick(items[activeIdx]);
                } else if (draft.trim()) {
                  e.preventDefault();
                  onChange(draft.trim().toUpperCase());
                  setOpen(false);
                  setFocused(false);
                  inputRef.current?.blur();
                }
              } else if (e.key === "Escape") {
                e.preventDefault();
                setDraft(value);
                setOpen(false);
                setFocused(false);
                inputRef.current?.blur();
              }
            }}
            className={`w-full rounded-lg border border-cyan-500/80 ring-1 ring-cyan-500/20 bg-slate-900/95 pl-3 pr-8 py-2 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none ${inputClassName}`}
          />
          <Search className="w-3.5 h-3.5 text-slate-500 pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2" />
        </div>
      )}

      {open && (
        <AutocompleteMenu
          menuRef={menuRef}
          listboxId={listboxId}
          pos={pos}
          items={items}
          loading={loading}
          query={searchQuery}
          activeIdx={activeIdx}
          catalogTotal={catalogTotal}
          syncingCatalog={syncingCatalog}
          onHoverIdx={setActiveIdx}
          onPick={handlePick}
          onSyncCatalog={() => void handleSyncCatalog()}
        />
      )}
    </div>
  );
}

/* ============================================================================
 * Multi-Symbol Autocomplete Input (for Online Incremental Sync toolbar)
 * Supports searching by Chinese/English name (e.g. 工业富联, 中际旭创, AMD),
 * rendering clean `code + muted name` tags, and comma-pasting multiple symbols.
 * ========================================================================== */

interface SymbolMultiInputProps {
  symbols: string[];
  symbolNames?: Record<string, string>;
  onChange: (symbols: string[]) => void;
  onResolveName?: (symbol: string, name: string) => void;
  onCatalogSynced?: () => void;
  placeholder?: string;
  className?: string;
}

export function SymbolMultiInput({
  symbols,
  symbolNames,
  onChange,
  onResolveName,
  onCatalogSynced,
  placeholder = "输入代码或名称如 工业富联、中际旭创、AMD（留空同步观察池）",
  className = "",
}: SymbolMultiInputProps) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [activeIdx, setActiveIdx] = useState(0);
  const [syncingCatalog, setSyncingCatalog] = useState(false);
  const [localNames, setLocalNames] = useState<Record<string, string>>({});

  const containerRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const listboxId = useId();

  const { items, loading, catalogTotal, setCatalogTotal } = useSymbolSearch(open, query);
  const pos = useDropdownPosition(containerRef, open, 340);

  useEffect(() => {
    setActiveIdx(0);
  }, [items.length, query]);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (containerRef.current?.contains(target) || menuRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
    };
    document.addEventListener("mousedown", handlePointerDown);
    return () => document.removeEventListener("mousedown", handlePointerDown);
  }, [open]);

  const addSymbol = (sym: string, name?: string) => {
    const clean = sym.trim().toUpperCase();
    if (!clean) return;
    if (!symbols.includes(clean)) {
      onChange([...symbols, clean]);
    }
    if (name) {
      setLocalNames((prev) => ({ ...prev, [clean]: name }));
      onResolveName?.(clean, name);
    }
    setQuery("");
  };

  const removeSymbol = (sym: string) => {
    onChange(symbols.filter((s) => s !== sym));
  };

  const handlePick = (item: SymbolSearchItem) => {
    addSymbol(item.symbol, item.name);
    inputRef.current?.focus();
  };

  const handleSyncCatalog = async () => {
    setSyncingCatalog(true);
    try {
      const res = await api.syncCatalog();
      setCatalogTotal(res.total_catalog_size);
      const parts = Object.entries(res.by_market)
        .map(([k, v]) => `${k} ${v.toLocaleString()}`)
        .join(" · ");
      toast.success(`三地证券目录已同步（共 ${res.total_catalog_size.toLocaleString()} 只）`, {
        description: parts,
      });
      onCatalogSynced?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSyncingCatalog(false);
    }
  };

  return (
    <div ref={containerRef} className={`relative ${className}`}>
      <div
        onClick={() => {
          inputRef.current?.focus();
          setOpen(true);
        }}
        className={`flex flex-wrap items-center gap-1.5 min-h-[34px] rounded-lg border bg-slate-900/90 px-2.5 py-1 transition cursor-text ${
          open
            ? "border-cyan-500/80 ring-1 ring-cyan-500/20"
            : "border-slate-700/80 hover:border-slate-600/90"
        }`}
      >
        {symbols.map((sym) => {
          const name = symbolNames?.[sym.toUpperCase()] || localNames[sym.toUpperCase()] || "";
          return (
            <span
              key={sym}
              className="inline-flex items-center gap-1 rounded-md bg-slate-800/90 border border-slate-700/70 px-2 py-0.5 text-xs"
            >
              <span className="font-mono-num font-medium text-slate-100">{sym}</span>
              {name && <span className="text-slate-400 text-[11px] font-sans">{name}</span>}
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  removeSymbol(sym);
                }}
                className="text-slate-500 hover:text-slate-200 ml-0.5 cursor-pointer"
                aria-label={`移除 ${sym}`}
              >
                <X className="w-3 h-3" />
              </button>
            </span>
          );
        })}

        <input
          ref={inputRef}
          type="text"
          role="combobox"
          aria-expanded={open}
          aria-controls={open ? listboxId : undefined}
          value={query}
          onFocus={() => setOpen(true)}
          onBlur={() => {
            const trimmed = query.trim().toUpperCase();
            if (trimmed && trimmed.includes(".")) {
              addSymbol(trimmed);
            }
          }}
          onChange={(e) => {
            const val = e.target.value;
            // Support pasting comma-separated codes directly (e.g. "700.HK, AAPL.US")
            if (val.includes(",") || val.includes("，")) {
              const parts = val
                .split(/[,，]+/)
                .map((s) => s.trim())
                .filter(Boolean);
              const nextSyms = [...symbols];
              let leftover = "";
              for (const part of parts) {
                if (part.includes(".")) {
                  const u = part.toUpperCase();
                  if (!nextSyms.includes(u)) nextSyms.push(u);
                } else {
                  leftover = part;
                }
              }
              onChange(nextSyms);
              setQuery(leftover);
            } else {
              setQuery(val);
            }
            if (!open) setOpen(true);
          }}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setOpen(true);
              setActiveIdx((prev) => (prev + 1) % Math.max(items.length, 1));
            } else if (e.key === "ArrowUp") {
              e.preventDefault();
              setOpen(true);
              setActiveIdx((prev) => (prev - 1 + Math.max(items.length, 1)) % Math.max(items.length, 1));
            } else if (e.key === "Enter") {
              if (open && items[activeIdx]) {
                e.preventDefault();
                handlePick(items[activeIdx]);
              } else if (query.trim().includes(".")) {
                e.preventDefault();
                addSymbol(query.trim());
              }
            } else if (e.key === "Backspace" && !query && symbols.length > 0) {
              removeSymbol(symbols[symbols.length - 1]);
            } else if (e.key === "Escape") {
              setOpen(false);
            }
          }}
          placeholder={symbols.length === 0 ? placeholder : "继续搜索添加..."}
          className="flex-1 min-w-[140px] bg-transparent py-0.5 text-xs text-slate-100 placeholder:text-slate-500 focus:outline-none"
        />
      </div>

      {open && (
        <AutocompleteMenu
          menuRef={menuRef}
          listboxId={listboxId}
          pos={pos}
          items={items}
          loading={loading}
          query={query}
          activeIdx={activeIdx}
          catalogTotal={catalogTotal}
          syncingCatalog={syncingCatalog}
          onHoverIdx={setActiveIdx}
          onPick={handlePick}
          onSyncCatalog={() => void handleSyncCatalog()}
        />
      )}
    </div>
  );
}
