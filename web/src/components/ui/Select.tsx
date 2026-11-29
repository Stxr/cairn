import { type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";
import type { HelpEntry } from "../../lib/glossary";
import { HelpPopover } from "./HelpPopover";

export interface SelectOption<T extends string = string> {
  value: T;
  label: string;
  hint?: string;
  icon?: ReactNode;
  help?: HelpEntry;
}

interface SelectProps<T extends string = string> {
  value: T;
  options: SelectOption<T>[];
  onChange: (value: T) => void;
  disabled?: boolean;
  placeholder?: string;
  className?: string;
  buttonClassName?: string;
  align?: "left" | "right";
  ariaLabel?: string;
}

interface MenuPosition {
  top: number;
  left: number;
  width: number;
  openUpward: boolean;
  maxHeight: number;
}

export function Select<T extends string = string>({
  value,
  options,
  onChange,
  disabled = false,
  placeholder = "请选择",
  className = "",
  buttonClassName = "",
  align = "left",
  ariaLabel,
}: SelectProps<T>) {
  const [open, setOpen] = useState(false);
  const [activeIdx, setActiveIdx] = useState<number>(-1);
  const [pos, setPos] = useState<MenuPosition | null>(null);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const listboxId = useId();

  const selectedIndex = options.findIndex((o) => o.value === value);
  const selectedOption = selectedIndex >= 0 ? options[selectedIndex] : undefined;

  const updatePosition = () => {
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const viewportH = window.innerHeight;
    const viewportW = window.innerWidth;
    const spaceBelow = viewportH - rect.bottom - 12;
    const spaceAbove = rect.top - 12;
    const estimatedHeight = Math.min(300, options.length * 36 + 12);
    const openUpward = spaceBelow < estimatedHeight && spaceAbove > spaceBelow;
    const maxHeight = Math.max(120, Math.min(300, openUpward ? spaceAbove : spaceBelow));
    const menuWidth = Math.max(rect.width, 168);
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
  };

  useLayoutEffect(() => {
    if (!open) return;
    updatePosition();
    setActiveIdx(selectedIndex >= 0 ? selectedIndex : 0);
  }, [open]);

  useEffect(() => {
    if (!open) return;

    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as Element | null;
      if (!target) return;
      if (
        triggerRef.current?.contains(target) ||
        menuRef.current?.contains(target) ||
        target.closest?.('[data-help-popover="true"]')
      ) {
        return;
      }
      setOpen(false);
    };

    const handleScroll = (e: Event) => {
      if (menuRef.current && e.target instanceof Node && menuRef.current.contains(e.target)) {
        return;
      }
      updatePosition();
    };

    const handleResize = () => updatePosition();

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
            onChange(picked.value);
            setOpen(false);
            triggerRef.current?.focus();
          }
          return curr;
        });
      }
    };

    document.addEventListener("mousedown", handlePointerDown);
    window.addEventListener("scroll", handleScroll, true);
    window.addEventListener("resize", handleResize);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      window.removeEventListener("scroll", handleScroll, true);
      window.removeEventListener("resize", handleResize);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, options, onChange]);

  useEffect(() => {
    if (!open || activeIdx < 0 || !menuRef.current) return;
    const activeEl = menuRef.current.querySelector<HTMLElement>(`[data-option-idx="${activeIdx}"]`);
    activeEl?.scrollIntoView({ block: "nearest" });
  }, [open, activeIdx]);

  return (
    <div className={`relative ${className}`}>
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
              maxWidth: "min(380px, calc(100vw - 16px))",
              maxHeight: pos.maxHeight,
              zIndex: 9999,
            }}
            className="overflow-y-auto rounded-xl border border-slate-700/80 bg-[#0d1526]/98 backdrop-blur-xl p-1 shadow-2xl shadow-black/65 ring-1 ring-cyan-400/10"
          >
            {options.map((opt, idx) => {
              const isSelected = opt.value === value;
              const isActive = idx === activeIdx;
              return (
                <div
                  key={opt.value}
                  role="option"
                  tabIndex={-1}
                  aria-selected={isSelected}
                  data-option-idx={idx}
                  onMouseEnter={() => setActiveIdx(idx)}
                  onClick={() => {
                    onChange(opt.value);
                    setOpen(false);
                    triggerRef.current?.focus();
                  }}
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
            })}
          </div>,
          document.body
        )}
    </div>
  );
}
