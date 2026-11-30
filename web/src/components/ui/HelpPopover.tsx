import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { HelpCircle, Lightbulb, X } from "lucide-react";
import type { HelpEntry } from "../../lib/glossary";

interface HelpPopoverProps {
  entry: HelpEntry;
  size?: "xs" | "sm";
  className?: string;
  ariaLabel?: string;
}

interface PopoverPos {
  top: number;
  left: number;
  width: number;
}

export function HelpPopover({
  entry,
  size = "xs",
  className = "",
  ariaLabel,
}: HelpPopoverProps) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<PopoverPos | null>(null);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);

  const computePos = () => {
    const el = btnRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(340, vw - 24);
    const estHeight = panelRef.current?.offsetHeight ?? 270;

    let left = rect.left + rect.width / 2 - width / 2;
    if (left + width > vw - 12) left = vw - width - 12;
    if (left < 12) left = 12;

    let top = rect.bottom + 8;
    if (top + estHeight > vh - 12 && rect.top - estHeight - 8 > 12) {
      top = rect.top - estHeight - 8;
    } else if (top + estHeight > vh - 12) {
      top = Math.max(12, vh - estHeight - 12);
    }

    setPos({ top, left, width });
  };

  useLayoutEffect(() => {
    if (!open) return;
    computePos();
    const raf = window.requestAnimationFrame(computePos);
    return () => window.cancelAnimationFrame(raf);
  }, [open, entry.title]);

  useEffect(() => {
    if (!open) return;

    const handleOutside = (e: MouseEvent) => {
      const target = e.target as Node;
      if (btnRef.current?.contains(target) || panelRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
    };
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setOpen(false);
      }
    };
    const handleReposition = () => computePos();

    document.addEventListener("mousedown", handleOutside, true);
    document.addEventListener("keydown", handleKey);
    window.addEventListener("resize", handleReposition);
    window.addEventListener("scroll", handleReposition, true);
    return () => {
      document.removeEventListener("mousedown", handleOutside, true);
      document.removeEventListener("keydown", handleKey);
      window.removeEventListener("resize", handleReposition);
      window.removeEventListener("scroll", handleReposition, true);
    };
  }, [open]);

  const iconCls = size === "sm" ? "w-3.5 h-3.5" : "w-3 h-3";
  // When triggered inside a top-layer <dialog>, portal into that dialog so the popover stays above it
  const portalTarget = btnRef.current?.closest("dialog") ?? document.body;

  return (
    <>
      <button
        ref={btnRef}
        type="button"
        aria-label={ariaLabel ?? `查看「${entry.title}」解释`}
        title={`点击查看「${entry.title}」白话解读`}
        onMouseDown={(e) => {
          e.stopPropagation();
        }}
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
          setOpen((v) => !v);
        }}
        className={`inline-flex items-center justify-center rounded-full p-0.5 transition cursor-pointer ${
          open
            ? "text-cyan-300 bg-cyan-500/20 ring-1 ring-cyan-400/40"
            : "text-slate-500 hover:text-cyan-300 hover:bg-cyan-500/15"
        } ${className}`}
      >
        <HelpCircle className={iconCls} />
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={panelRef}
            role="dialog"
            data-help-popover="true"
            aria-label={entry.title}
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => e.stopPropagation()}
            style={{
              position: "fixed",
              top: pos.top,
              left: pos.left,
              width: pos.width,
              zIndex: 10050,
            }}
            className="rounded-xl border border-cyan-500/35 bg-[#0b1325]/98 backdrop-blur-xl shadow-2xl shadow-black/75 ring-1 ring-cyan-400/15 overflow-hidden text-left"
          >
            {/* Header */}
            <div className="flex items-start justify-between gap-2 px-3.5 py-2.5 border-b border-slate-800/80 bg-gradient-to-r from-cyan-500/10 via-slate-900/60 to-transparent">
              <div className="min-w-0 space-y-0.5">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-semibold text-slate-100">{entry.title}</span>
                  {entry.badge && (
                    <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">
                      {entry.badge}
                    </span>
                  )}
                </div>
                {entry.subtitle && (
                  <div className="text-[10px] font-mono-num text-slate-400">{entry.subtitle}</div>
                )}
              </div>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  setOpen(false);
                }}
                className="p-1 rounded-md text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer shrink-0"
                aria-label="关闭解释弹窗"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>

            {/* Body */}
            <div className="px-3.5 py-3 space-y-2.5 max-h-[min(460px,calc(100vh-140px))] overflow-y-auto">
              <p className="text-[12px] leading-relaxed text-slate-200">{entry.summary}</p>

              {entry.sections.length > 0 && (
                <div className="space-y-2 border-t border-slate-800/70 pt-2">
                  {entry.sections.map((sec) => (
                    <div key={sec.label} className="space-y-0.5">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-cyan-300/90">
                        {sec.label}
                      </div>
                      <p className="text-[11px] leading-relaxed text-slate-300">{sec.text}</p>
                    </div>
                  ))}
                </div>
              )}

              {entry.tip && (
                <div className="flex items-start gap-2 rounded-lg border border-amber-500/25 bg-amber-500/8 px-2.5 py-2 text-[11px] leading-relaxed text-amber-200/95">
                  <Lightbulb className="w-3.5 h-3.5 text-amber-400 shrink-0 mt-0.5" />
                  <span>{entry.tip}</span>
                </div>
              )}
            </div>
          </div>,
          portalTarget
        )}
    </>
  );
}
