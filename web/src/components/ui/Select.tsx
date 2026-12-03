import {
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Search, X } from "lucide-react";
import { DEFAULT_MAX_RECENT_ITEMS, useRecentItems } from "../../hooks/useRecentItems";
import type { HelpEntry } from "../../lib/glossary";
import { HelpPopover } from "./HelpPopover";
import { RecentChips } from "./RecentChips";

export interface SelectOption<T extends string = string> {
  value: T;
  label: string;
  hint?: string;
  /** Extra keywords matched by searchable mode (e.g., description, category, alias). */
  keywords?: string;
  icon?: ReactNode;
  help?: HelpEntry;
}

export interface SelectProps<T extends string = string> {
  value: T;
  options: SelectOption<T>[];
  onChange: (value: T) => void;
  disabled?: boolean;
  placeholder?: string;
  searchPlaceholder?: string;
  className?: string;
  buttonClassName?: string;
  align?: "left" | "right";
  ariaLabel?: string;
  /** Enable combobox search filtering (auto-enabled when `recentStorageKey` or `allowCustomValue` is set). */
  searchable?: boolean;
  /** Allow typing and committing a custom value not present in `options`. */
  allowCustomValue?: boolean;
  /** When provided, persists MRU selections in localStorage and renders quick-pick history chips below the control. */
  recentStorageKey?: string;
  maxRecent?: number;
  recentLabel?: string;
  recentCompact?: boolean;
  recentClassName?: string;
  /** Show each option's `hint` as a secondary tag inside the recent history chip (default true). */
  showRecentHint?: boolean;
  emptyText?: string;
}

interface MenuPosition {
  top: number;
  left: number;
  width: number;
  openUpward: boolean;
  maxHeight: number;
}

function matchesSearch<T extends string>(opt: SelectOption<T>, rawQuery: string): boolean {
  const q = rawQuery.trim().toLowerCase();
  if (!q) return true;
  const haystack = `${opt.label} ${opt.value} ${opt.hint ?? ""} ${opt.keywords ?? ""}`.toLowerCase();
  const tokens = q.split(/\s+/).filter(Boolean);
  return tokens.every((tok) => haystack.includes(tok));
}

export function Select<T extends string = string>({
  value,
  options,
  onChange,
  disabled = false,
  placeholder = "请选择",
  searchPlaceholder,
  className = "",
  buttonClassName = "",
  align = "left",
  ariaLabel,
  searchable = false,
  allowCustomValue = false,
  recentStorageKey,
  maxRecent = DEFAULT_MAX_RECENT_ITEMS,
  recentLabel,
  recentCompact = false,
  recentClassName = "mt-1.5",
  showRecentHint = true,
  emptyText = "未找到匹配项",
}: SelectProps<T>) {
  const isSearchable = searchable || Boolean(recentStorageKey) || allowCustomValue;

  const [open, setOpen] = useState(false);
  const [focused, setFocused] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState<number>(-1);
  const [pos, setPos] = useState<MenuPosition | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const listboxId = useId();

  const recent = useRecentItems(recentStorageKey, maxRecent);

  const selectedIndex = options.findIndex((o) => o.value === value);
  const selectedOption = selectedIndex >= 0 ? options[selectedIndex] : undefined;

  const filteredOptions = useMemo(() => {
    if (!isSearchable || !query.trim()) return options;
    return options.filter((opt) => matchesSearch(opt, query));
  }, [isSearchable, options, query]);

  const trimmedQuery = query.trim();
  const hasExactMatch = useMemo(() => {
    if (!trimmedQuery) return true;
    const low = trimmedQuery.toLowerCase();
    return options.some(
      (o) => o.value.toLowerCase() === low || o.label.toLowerCase() === low
    );
  }, [options, trimmedQuery]);
  const showCustomPickRow = Boolean(allowCustomValue && trimmedQuery && !hasExactMatch);

  // Seed current value into MRU history on first mount when history is still empty
  useEffect(() => {
    if (!recentStorageKey || !value || recent.items.length > 0) return;
    if (selectedOption) {
      recent.record(selectedOption.value, selectedOption.label, selectedOption.hint);
    } else if (allowCustomValue) {
      recent.record(value, value);
    }
  }, [recentStorageKey, value, selectedOption, allowCustomValue, recent.items.length, recent.record]);

  const commitOption = useCallback(
    (opt: SelectOption<T>) => {
      onChange(opt.value);
      if (recentStorageKey) {
        recent.record(opt.value, opt.label, opt.hint);
      }
      setQuery("");
      setOpen(false);
      setFocused(false);
      if (isSearchable) {
        inputRef.current?.blur();
      } else {
        triggerRef.current?.focus();
      }
    },
    [onChange, recentStorageKey, recent, isSearchable]
  );

  const commitCustomValue = useCallback(
    (rawVal: string) => {
      const cleaned = rawVal.trim();
      if (!cleaned) return;
      const matched = options.find((o) => o.value === cleaned);
      if (matched) {
        commitOption(matched);
        return;
      }
      onChange(cleaned as T);
      if (recentStorageKey) {
        recent.record(cleaned, cleaned);
      }
      setQuery("");
      setOpen(false);
      setFocused(false);
      inputRef.current?.blur();
    },
    [options, commitOption, onChange, recentStorageKey, recent]
  );

  const updatePosition = useCallback(() => {
    const el = containerRef.current ?? triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const viewportH = window.innerHeight;
    const viewportW = window.innerWidth;
    const spaceBelow = viewportH - rect.bottom - 12;
    const spaceAbove = rect.top - 12;
    const itemCount = Math.max(filteredOptions.length + (showCustomPickRow ? 1 : 0), 1);
    const estimatedHeight = Math.min(320, itemCount * 36 + 16);
    const openUpward = spaceBelow < estimatedHeight && spaceAbove > spaceBelow;
    const maxHeight = Math.max(128, Math.min(320, openUpward ? spaceAbove : spaceBelow));
    const menuWidth = Math.max(rect.width, 180);
    let left = align === "right" ? rect.right - menuWidth : rect.left;
    if (left + menuWidth > viewportW - 8) {
      left = Math.max(8, viewportW - menuWidth - 8);
    }
    if (left < 8) left = 8;

    setPos({
      top: openUpward ? rect.top - 6 : rect.bottom + 6,
      left,
      width: menuWidth,
      openUpward,
      maxHeight,
    });
  }, [align, filteredOptions.length, showCustomPickRow]);

  useLayoutEffect(() => {
    if (!open) return;
    updatePosition();
    if (isSearchable) {
      const idx = filteredOptions.findIndex((o) => o.value === value);
      setActiveIdx(query.trim() ? 0 : idx >= 0 ? idx : 0);
    } else {
      setActiveIdx(selectedIndex >= 0 ? selectedIndex : 0);
    }
  }, [open, query, filteredOptions.length, isSearchable, selectedIndex, value, updatePosition]);

  useEffect(() => {
    if (!open) return;

    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as Element | null;
      if (!target) return;
      if (
        containerRef.current?.contains(target) ||
        triggerRef.current?.contains(target) ||
        menuRef.current?.contains(target) ||
        target.closest?.('[data-help-popover="true"]')
      ) {
        return;
      }
      if (isSearchable && allowCustomValue && query.trim()) {
        commitCustomValue(query);
      } else {
        setOpen(false);
        setFocused(false);
        setQuery("");
      }
    };

    const handleScroll = (e: Event) => {
      if (menuRef.current && e.target instanceof Node && menuRef.current.contains(e.target)) {
        return;
      }
      updatePosition();
    };

    const handleResize = () => updatePosition();

    document.addEventListener("mousedown", handlePointerDown);
    window.addEventListener("scroll", handleScroll, true);
    window.addEventListener("resize", handleResize);

    if (!isSearchable) {
      const handleKeyDown = (e: KeyboardEvent) => {
        if (e.key === "Escape") {
          e.preventDefault();
          setOpen(false);
          triggerRef.current?.focus();
        } else if (e.key === "ArrowDown") {
          e.preventDefault();
          setActiveIdx((prev) => (prev + 1) % Math.max(options.length, 1));
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          setActiveIdx((prev) => (prev - 1 + options.length) % Math.max(options.length, 1));
        } else if (e.key === "Home") {
          e.preventDefault();
          setActiveIdx(0);
        } else if (e.key === "End") {
          e.preventDefault();
          setActiveIdx(Math.max(0, options.length - 1));
        } else if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          setActiveIdx((curr) => {
            const picked = options[curr];
            if (picked) {
              commitOption(picked);
            }
            return curr;
          });
        }
      };
      document.addEventListener("keydown", handleKeyDown);
      return () => {
        document.removeEventListener("mousedown", handlePointerDown);
        window.removeEventListener("scroll", handleScroll, true);
        window.removeEventListener("resize", handleResize);
        document.removeEventListener("keydown", handleKeyDown);
      };
    }

    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      window.removeEventListener("scroll", handleScroll, true);
      window.removeEventListener("resize", handleResize);
    };
  }, [open, options, isSearchable, allowCustomValue, query, commitOption, commitCustomValue, updatePosition]);

  useEffect(() => {
    if (!open || activeIdx < 0 || !menuRef.current) return;
    const activeEl = menuRef.current.querySelector<HTMLElement>(`[data-option-idx="${activeIdx}"]`);
    activeEl?.scrollIntoView({ block: "nearest" });
  }, [open, activeIdx]);

  // Build visible MRU history chips, synced with latest option labels
  const recentChips = useMemo(() => {
    if (!recentStorageKey || recent.items.length === 0) return [];
    const optMap = new Map(options.map((o) => [o.value as string, o]));
    const chips: { value: string; label: string; sublabel?: string }[] = [];
    for (const item of recent.items) {
      const opt = optMap.get(item.value);
      if (!opt && !allowCustomValue) continue;
      const chipLabel = opt?.label || item.label || item.value;
      const chipSub = showRecentHint ? (opt?.hint || item.sublabel || undefined) : undefined;
      chips.push({
        value: item.value,
        label: chipLabel,
        sublabel: chipSub && chipSub !== chipLabel ? chipSub : undefined,
      });
    }
    return chips;
  }, [recentStorageKey, recent.items, options, allowCustomValue, showRecentHint]);

  const enterSearchMode = () => {
    if (disabled) return;
    setQuery("");
    setFocused(true);
    setOpen(true);
    window.requestAnimationFrame(() => inputRef.current?.focus());
  };

  const displayLabel = selectedOption ? selectedOption.label : value || "";
  const showCleanDisplay = isSearchable && !focused && Boolean(displayLabel);
  const activeOptionId =
    open && activeIdx >= 0 && activeIdx < filteredOptions.length
      ? `${listboxId}-opt-${activeIdx}`
      : undefined;

  return (
    <div className={className}>
      <div ref={containerRef} className="relative">
        {!isSearchable ? (
          <button
            ref={triggerRef}
            type="button"
            disabled={disabled}
            aria-haspopup="listbox"
            aria-expanded={open}
            aria-controls={open ? listboxId : undefined}
            aria-label={ariaLabel}
            onClick={() => {
              if (!disabled) setOpen((v) => !v);
            }}
            onKeyDown={(e) => {
              if (!open && (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ")) {
                e.preventDefault();
                setOpen(true);
              }
            }}
            className={`w-full inline-flex items-center justify-between gap-2 rounded-lg border bg-slate-900/90 px-3 py-2 text-xs text-slate-100 transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
              open
                ? "border-cyan-500/80 ring-1 ring-cyan-500/25 bg-slate-900"
                : "border-slate-700/80 hover:border-slate-600/90 hover:bg-slate-900"
            } ${buttonClassName}`}
          >
            <span className="inline-flex items-center gap-1.5 min-w-0 text-left">
              {selectedOption?.icon}
              <span className="truncate">
                {selectedOption ? selectedOption.label : <span className="text-slate-500">{placeholder}</span>}
              </span>
            </span>
            <ChevronDown
              className={`w-3.5 h-3.5 shrink-0 transition-transform duration-150 ${
                open ? "rotate-180 text-cyan-400" : "text-slate-400"
              }`}
            />
          </button>
        ) : showCleanDisplay ? (
          <button
            ref={triggerRef}
            type="button"
            disabled={disabled}
            aria-haspopup="listbox"
            aria-expanded={false}
            aria-label={ariaLabel}
            onClick={enterSearchMode}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                enterSearchMode();
              }
            }}
            className={`w-full inline-flex items-center justify-between gap-2 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 text-left hover:border-slate-600/90 hover:bg-slate-900 transition cursor-text disabled:opacity-50 disabled:cursor-not-allowed ${buttonClassName}`}
          >
            <span className="inline-flex items-center gap-1.5 min-w-0">
              {selectedOption?.icon}
              <span className="font-medium text-slate-100 truncate">{displayLabel}</span>
              {selectedOption?.hint && (
                <span className="text-[10px] font-mono-num text-slate-400/90 shrink-0">
                  {selectedOption.hint}
                </span>
              )}
            </span>
            <ChevronDown className="w-3.5 h-3.5 shrink-0 text-slate-400" />
          </button>
        ) : (
          <div className="relative flex items-center">
            <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 pointer-events-none" />
            <input
              ref={inputRef}
              type="text"
              disabled={disabled}
              role="combobox"
              aria-expanded={open}
              aria-controls={open ? listboxId : undefined}
              aria-autocomplete="list"
              aria-activedescendant={activeOptionId}
              aria-label={ariaLabel}
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={query}
              placeholder={
                searchPlaceholder ||
                (displayLabel ? `${displayLabel} · 输入关键词搜索` : placeholder)
              }
              onFocus={() => {
                setFocused(true);
                setOpen(true);
              }}
              onChange={(e) => {
                setQuery(e.target.value);
                if (!open) setOpen(true);
              }}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing) return;
                if (e.key === "ArrowDown") {
                  e.preventDefault();
                  setOpen(true);
                  setActiveIdx((prev) =>
                    filteredOptions.length > 0 ? (prev + 1) % filteredOptions.length : -1
                  );
                } else if (e.key === "ArrowUp") {
                  e.preventDefault();
                  setOpen(true);
                  setActiveIdx((prev) =>
                    filteredOptions.length > 0
                      ? (prev - 1 + filteredOptions.length) % filteredOptions.length
                      : -1
                  );
                } else if (e.key === "Home") {
                  if (open && filteredOptions.length > 0) {
                    e.preventDefault();
                    setActiveIdx(0);
                  }
                } else if (e.key === "End") {
                  if (open && filteredOptions.length > 0) {
                    e.preventDefault();
                    setActiveIdx(filteredOptions.length - 1);
                  }
                } else if (e.key === "Enter") {
                  if (open && activeIdx >= 0 && filteredOptions[activeIdx]) {
                    e.preventDefault();
                    commitOption(filteredOptions[activeIdx]);
                  } else if (allowCustomValue && query.trim()) {
                    e.preventDefault();
                    commitCustomValue(query);
                  }
                } else if (e.key === "Escape") {
                  e.preventDefault();
                  setQuery("");
                  setOpen(false);
                  setFocused(false);
                  inputRef.current?.blur();
                } else if (e.key === "Tab") {
                  if (allowCustomValue && query.trim()) {
                    commitCustomValue(query);
                  } else {
                    setQuery("");
                    setOpen(false);
                    setFocused(false);
                  }
                }
              }}
              className={`w-full rounded-lg border bg-slate-900 pl-8 pr-8 py-2 text-xs text-slate-100 placeholder:text-slate-500 transition focus:outline-none disabled:opacity-50 ${
                open
                  ? "border-cyan-500/80 ring-1 ring-cyan-500/25"
                  : "border-slate-700/80 hover:border-slate-600/90"
              } ${buttonClassName}`}
            />
            {query ? (
              <button
                type="button"
                aria-label="清除搜索词"
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => {
                  setQuery("");
                  inputRef.current?.focus();
                }}
                className="absolute right-2 p-0.5 rounded text-slate-400 hover:text-slate-100 cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            ) : (
              <button
                type="button"
                tabIndex={-1}
                aria-label={open ? "收起选项" : "展开选项"}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => {
                  if (open) {
                    setOpen(false);
                    setFocused(false);
                    inputRef.current?.blur();
                  } else {
                    setOpen(true);
                    inputRef.current?.focus();
                  }
                }}
                className="absolute right-2 p-0.5 text-slate-400 hover:text-slate-200 cursor-pointer"
              >
                <ChevronDown
                  className={`w-3.5 h-3.5 transition-transform duration-150 ${
                    open ? "rotate-180 text-cyan-400" : ""
                  }`}
                />
              </button>
            )}
          </div>
        )}
      </div>

      {recentStorageKey && recentChips.length > 0 && (
        <RecentChips
          items={recentChips}
          activeValue={value}
          onSelect={(val) => {
            const opt = options.find((o) => o.value === val);
            if (opt) {
              commitOption(opt);
            } else if (allowCustomValue) {
              commitCustomValue(val);
            }
          }}
          onRemove={(val) => recent.remove(val)}
          label={recentLabel}
          compact={recentCompact}
          className={recentClassName}
        />
      )}

      {open &&
        pos &&
        createPortal(
          <div
            ref={menuRef}
            id={listboxId}
            role="listbox"
            style={{
              position: "fixed",
              top: pos.openUpward ? undefined : pos.top,
              bottom: pos.openUpward ? window.innerHeight - pos.top : undefined,
              left: pos.left,
              minWidth: pos.width,
              maxWidth: "min(420px, calc(100vw - 16px))",
              maxHeight: pos.maxHeight,
              zIndex: 9999,
            }}
            className="overflow-y-auto rounded-xl border border-slate-700/80 bg-[#0d1526]/98 backdrop-blur-xl p-1 shadow-2xl shadow-black/65 ring-1 ring-cyan-400/10"
          >
            {showCustomPickRow && (
              <div
                role="option"
                tabIndex={-1}
                aria-selected={false}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => commitCustomValue(trimmedQuery)}
                className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs text-cyan-200 bg-cyan-500/10 hover:bg-cyan-500/20 transition cursor-pointer mb-0.5"
              >
                <span className="truncate">
                  使用自定义值：<strong className="font-mono-num">{trimmedQuery}</strong>
                </span>
                <span className="text-[10px] text-cyan-300/80 shrink-0">Enter</span>
              </div>
            )}

            {filteredOptions.length === 0 && !showCustomPickRow ? (
              <div className="px-3 py-4 text-center text-xs text-slate-500">{emptyText}</div>
            ) : (
              filteredOptions.map((opt, idx) => {
                const isSelected = opt.value === value;
                const isActive = idx === activeIdx;
                return (
                  <div
                    key={opt.value}
                    id={`${listboxId}-opt-${idx}`}
                    role="option"
                    tabIndex={-1}
                    aria-selected={isSelected}
                    data-option-idx={idx}
                    onMouseEnter={() => setActiveIdx(idx)}
                    onMouseDown={(e) => {
                      if (isSearchable) e.preventDefault();
                    }}
                    onClick={() => commitOption(opt)}
                    className={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition cursor-pointer select-none ${
                      isSelected
                        ? "bg-cyan-500/15 text-cyan-200 font-medium"
                        : isActive
                        ? "bg-slate-800/85 text-slate-100"
                        : "text-slate-300 hover:bg-slate-800/75 hover:text-slate-100"
                    }`}
                  >
                    <span className="flex items-center gap-2 min-w-0">
                      <span className="w-3.5 shrink-0 flex items-center justify-center">
                        {isSelected && <Check className="w-3.5 h-3.5 text-cyan-400" />}
                      </span>
                      {opt.icon}
                      <span className="truncate">{opt.label}</span>
                    </span>
                    <span className="flex items-center gap-1.5 shrink-0">
                      {opt.hint && (
                        <span
                          className={`text-[10px] font-mono-num ${
                            isSelected ? "text-cyan-300/80" : "text-slate-500"
                          }`}
                        >
                          {opt.hint}
                        </span>
                      )}
                      {opt.help && <HelpPopover entry={opt.help} size="xs" />}
                    </span>
                  </div>
                );
              })
            )}
          </div>,
          document.body
        )}
    </div>
  );
}
