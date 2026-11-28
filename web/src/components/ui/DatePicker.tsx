import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Calendar,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  X,
} from "lucide-react";

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"];

function pad2(n: number): string {
  return n < 10 ? `0${n}` : String(n);
}

function toIsoDate(d: Date): string {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

function parseIsoDate(raw: string): Date | null {
  if (!raw || raw.length < 10) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw.slice(0, 10));
  if (!m) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]) - 1;
  const day = Number(m[3]);
  const d = new Date(y, mo, day);
  if (d.getFullYear() !== y || d.getMonth() !== mo || d.getDate() !== day) return null;
  return d;
}

function todayIso(): string {
  return toIsoDate(new Date());
}

function daysAgoIso(days: number): string {
  const d = new Date();
  d.setDate(d.getDate() - days);
  return toIsoDate(d);
}

function buildMonthGrid(year: number, monthIdx: number): { iso: string; day: number; inMonth: boolean }[] {
  const firstOfMonth = new Date(year, monthIdx, 1);
  // Monday = 0 .. Sunday = 6
  const startDow = (firstOfMonth.getDay() + 6) % 7;
  const startDate = new Date(year, monthIdx, 1 - startDow);
  const cells: { iso: string; day: number; inMonth: boolean }[] = [];
  for (let i = 0; i < 42; i++) {
    const cur = new Date(startDate.getFullYear(), startDate.getMonth(), startDate.getDate() + i);
    cells.push({
      iso: toIsoDate(cur),
      day: cur.getDate(),
      inMonth: cur.getMonth() === monthIdx,
    });
  }
  return cells;
}

interface PopPos {
  top: number;
  left: number;
  width: number;
}

function usePopoverPos(
  triggerRef: React.RefObject<HTMLElement | null>,
  open: boolean,
  desiredW: number,
  desiredH: number,
  align: "left" | "right" = "left"
): PopPos | null {
  const [pos, setPos] = useState<PopPos | null>(null);

  const compute = () => {
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(desiredW, vw - 16);
    let left = align === "right" ? rect.right - width : rect.left;
    if (left + width > vw - 8) left = Math.max(8, vw - width - 8);
    if (left < 8) left = 8;

    let top = rect.bottom + 6;
    if (top + desiredH > vh - 10 && rect.top - desiredH - 6 > 10) {
      top = rect.top - desiredH - 6;
    } else if (top + desiredH > vh - 10) {
      top = Math.max(10, vh - desiredH - 10);
    }
    setPos({ top, left, width });
  };

  useLayoutEffect(() => {
    if (!open) return;
    compute();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onMove = () => compute();
    window.addEventListener("resize", onMove);
    window.addEventListener("scroll", onMove, true);
    return () => {
      window.removeEventListener("resize", onMove);
      window.removeEventListener("scroll", onMove, true);
    };
  }, [open]);

  return pos;
}

/* ============================================================================
 * Shared Calendar Month/Year Header + Grid
 * ========================================================================== */

interface CalendarGridProps {
  viewYear: number;
  viewMonth: number;
  onChangeView: (y: number, m: number) => void;
  min?: string;
  max?: string;
  selectedStart?: string;
  selectedEnd?: string;
  hoverIso?: string | null;
  onHoverIso?: (iso: string | null) => void;
  onSelectIso: (iso: string) => void;
}

function CalendarGrid({
  viewYear,
  viewMonth,
  onChangeView,
  min,
  max,
  selectedStart,
  selectedEnd,
  hoverIso,
  onHoverIso,
  onSelectIso,
}: CalendarGridProps) {
  const [mode, setMode] = useState<"day" | "month">("day");
  const cells = useMemo(() => buildMonthGrid(viewYear, viewMonth), [viewYear, viewMonth]);
  const today = todayIso();

  const shiftMonth = (delta: number) => {
    const d = new Date(viewYear, viewMonth + delta, 1);
    onChangeView(d.getFullYear(), d.getMonth());
  };

  // Compute visual preview range when user picked start and is hovering end
  const rangeBounds = useMemo(() => {
    if (!selectedStart) return null;
    const second = selectedEnd || hoverIso;
    if (!second) return { a: selectedStart, b: selectedStart };
    return selectedStart <= second
      ? { a: selectedStart, b: second }
      : { a: second, b: selectedStart };
  }, [selectedStart, selectedEnd, hoverIso]);

  return (
    <div className="space-y-2">
      {/* Month & Year Navigator */}
      <div className="flex items-center justify-between gap-1">
        <div className="flex items-center gap-0.5">
          <button
            type="button"
            onClick={() => onChangeView(viewYear - 1, viewMonth)}
            className="p-1 rounded-md text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer"
            title="上一年"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => shiftMonth(-1)}
            className="p-1 rounded-md text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer"
            title="上个月"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
          </button>
        </div>

        <button
          type="button"
          onClick={() => setMode((m) => (m === "day" ? "month" : "day"))}
          className="px-2.5 py-1 rounded-md text-xs font-semibold text-slate-100 hover:bg-slate-800/80 transition cursor-pointer font-mono-num"
          title="点击快速切换月份"
        >
          {viewYear} 年 {pad2(viewMonth + 1)} 月
        </button>

        <div className="flex items-center gap-0.5">
          <button
            type="button"
            onClick={() => shiftMonth(1)}
            className="p-1 rounded-md text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer"
            title="下个月"
          >
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => onChangeView(viewYear + 1, viewMonth)}
            className="p-1 rounded-md text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer"
            title="下一年"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {mode === "month" ? (
        <div className="grid grid-cols-3 gap-1.5 py-1">
          {Array.from({ length: 12 }, (_, idx) => {
            const active = idx === viewMonth;
            return (
              <button
                key={idx}
                type="button"
                onClick={() => {
                  onChangeView(viewYear, idx);
                  setMode("day");
                }}
                className={`py-2 rounded-lg text-xs font-medium transition cursor-pointer ${
                  active
                    ? "bg-cyan-500/20 text-cyan-200 border border-cyan-500/40"
                    : "bg-slate-900/70 text-slate-300 border border-slate-800 hover:bg-slate-800"
                }`}
              >
                {idx + 1} 月
              </button>
            );
          })}
        </div>
      ) : (
        <>
          <div className="grid grid-cols-7 gap-0.5 text-center text-[10px] font-medium text-slate-500">
            {WEEKDAYS.map((w) => (
              <div key={w} className="py-1">
                {w}
              </div>
            ))}
          </div>

          <div
            className="grid grid-cols-7 gap-y-0.5 text-center font-mono-num"
            onMouseLeave={() => onHoverIso?.(null)}
          >
            {cells.map((cell) => {
              const disabled = Boolean((min && cell.iso < min) || (max && cell.iso > max));
              const isStart = rangeBounds?.a === cell.iso;
              const isEnd = rangeBounds?.b === cell.iso;
              const inRange =
                rangeBounds !== null && cell.iso > rangeBounds.a && cell.iso < rangeBounds.b;
              const isToday = cell.iso === today;

              return (
                <button
                  key={cell.iso}
                  type="button"
                  disabled={disabled}
                  onMouseEnter={() => {
                    if (!disabled) onHoverIso?.(cell.iso);
                  }}
                  onClick={() => {
                    if (!disabled) onSelectIso(cell.iso);
                  }}
                  className={`relative h-7 text-[11px] transition cursor-pointer disabled:opacity-25 disabled:cursor-not-allowed ${
                    isStart || isEnd
                      ? "rounded-md bg-cyan-500 text-slate-950 font-bold shadow-sm shadow-cyan-500/30 z-10"
                      : inRange
                      ? "bg-cyan-500/18 text-cyan-100 rounded-none"
                      : cell.inMonth
                      ? "rounded-md text-slate-200 hover:bg-slate-800/90"
                      : "rounded-md text-slate-600 hover:bg-slate-800/50"
                  } ${isToday && !isStart && !isEnd ? "ring-1 ring-inset ring-cyan-400/50" : ""}`}
                >
                  {cell.day}
                </button>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}

/* ============================================================================
 * 1. Custom Dark Single DatePicker (for Global Market Timeline, etc.)
 * ========================================================================== */

interface DatePickerProps {
  value: string;
  onChange: (isoDate: string) => void;
  min?: string;
  max?: string;
  placeholder?: string;
  align?: "left" | "right";
  className?: string;
  buttonClassName?: string;
}

export function DatePicker({
  value,
  onChange,
  min,
  max,
  placeholder = "选择日期",
  align = "right",
  className = "",
  buttonClassName = "",
}: DatePickerProps) {
  const [open, setOpen] = useState(false);
  const anchorDate = parseIsoDate(value) ?? parseIsoDate(max ?? "") ?? new Date();
  const [viewYear, setViewYear] = useState(anchorDate.getFullYear());
  const [viewMonth, setViewMonth] = useState(anchorDate.getMonth());

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const pos = usePopoverPos(triggerRef, open, 276, 310, align);

  useEffect(() => {
    if (!open) return;
    const d = parseIsoDate(value) ?? parseIsoDate(max ?? "") ?? new Date();
    setViewYear(d.getFullYear());
    setViewMonth(d.getMonth());
  }, [open, value, max]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node;
      if (triggerRef.current?.contains(t) || popRef.current?.contains(t)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className={`relative inline-block ${className}`}>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1 text-xs font-mono-num transition cursor-pointer ${
          open
            ? "border-cyan-500/80 ring-1 ring-cyan-500/25 bg-slate-900 text-slate-100"
            : "border-slate-700/80 bg-slate-950/80 text-slate-200 hover:border-slate-600"
        } ${buttonClassName}`}
      >
        <span className="inline-flex items-center gap-1.5 min-w-0">
          <Calendar className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
          <span className={value ? "text-slate-100" : "text-slate-500 font-sans"}>
            {value || placeholder}
          </span>
        </span>
        {value && (
          <span
            role="button"
            tabIndex={-1}
            onClick={(e) => {
              e.stopPropagation();
              onChange("");
            }}
            className="text-slate-500 hover:text-slate-200"
            title="清除日期"
          >
            <X className="w-3 h-3" />
          </span>
        )}
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={popRef}
            style={{
              position: "fixed",
              top: pos.top,
              left: pos.left,
              width: pos.width,
              zIndex: 10020,
            }}
            className="rounded-xl border border-slate-700/80 bg-[#0b1325]/98 backdrop-blur-xl p-3 shadow-2xl shadow-black/75 ring-1 ring-cyan-400/10 space-y-2.5"
          >
            <CalendarGrid
              viewYear={viewYear}
              viewMonth={viewMonth}
              onChangeView={(y, m) => {
                setViewYear(y);
                setViewMonth(m);
              }}
              min={min}
              max={max}
              selectedStart={value || undefined}
              selectedEnd={value || undefined}
              onSelectIso={(iso) => {
                onChange(iso);
                setOpen(false);
              }}
            />

            <div className="flex items-center justify-between border-t border-slate-800/80 pt-2 text-[11px]">
              <button
                type="button"
                onClick={() => {
                  const t = max && todayIso() > max ? max : todayIso();
                  onChange(t);
                  setOpen(false);
                }}
                className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
              >
                选择最新日期
              </button>
              {value && (
                <button
                  type="button"
                  onClick={() => {
                    onChange("");
                    setOpen(false);
                  }}
                  className="text-slate-500 hover:text-slate-300 cursor-pointer"
                >
                  清空
                </button>
              )}
            </div>
          </div>,
          document.body
        )}
    </div>
  );
}

/* ============================================================================
 * 2. Custom Dark DateRangePicker (for Backtest / Compare / Grid / Research / Sync)
 * ========================================================================== */

interface DateRangePickerProps {
  startDate: string;
  endDate: string;
  onChange: (start: string, end: string) => void;
  allowOpenEnd?: boolean;
  align?: "left" | "right";
  className?: string;
}

export function DateRangePicker({
  startDate,
  endDate,
  onChange,
  allowOpenEnd = false,
  align = "left",
  className = "",
}: DateRangePickerProps) {
  const [open, setOpen] = useState(false);
  const [draftStart, setDraftStart] = useState(startDate);
  const [draftEnd, setDraftEnd] = useState(endDate);
  const [pickingEnd, setPickingEnd] = useState(false);
  const [hoverIso, setHoverIso] = useState<string | null>(null);

  const initDate = parseIsoDate(startDate) ?? parseIsoDate(endDate) ?? new Date();
  const [viewYear, setViewYear] = useState(initDate.getFullYear());
  const [viewMonth, setViewMonth] = useState(initDate.getMonth());

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const pos = usePopoverPos(triggerRef, open, 304, 376, align);

  useEffect(() => {
    if (!open) return;
    setDraftStart(startDate);
    setDraftEnd(endDate);
    setPickingEnd(false);
    setHoverIso(null);
    const anchor = parseIsoDate(endDate) ?? parseIsoDate(startDate) ?? new Date();
    setViewYear(anchor.getFullYear());
    setViewMonth(anchor.getMonth());
  }, [open, startDate, endDate]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node;
      if (triggerRef.current?.contains(t) || popRef.current?.contains(t)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const applyQuick = (s: string, e: string) => {
    setDraftStart(s);
    setDraftEnd(e);
    setPickingEnd(false);
    onChange(s, e);
    setOpen(false);
  };

  const handleSelectIso = (iso: string) => {
    if (!pickingEnd) {
      setDraftStart(iso);
      setDraftEnd("");
      setPickingEnd(true);
      if (allowOpenEnd) {
        onChange(iso, "");
      }
    } else {
      const [s, e] = draftStart && iso < draftStart ? [iso, draftStart] : [draftStart || iso, iso];
      setDraftStart(s);
      setDraftEnd(e);
      setPickingEnd(false);
      onChange(s, e);
      setOpen(false);
    }
  };

  const ytdStart = `${new Date().getFullYear()}-01-01`;
  const today = todayIso();

  return (
    <div className={`relative ${className}`}>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={`w-full inline-flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-xs font-mono-num transition cursor-pointer ${
          open
            ? "border-cyan-500/80 ring-1 ring-cyan-500/25 bg-slate-900 text-slate-100"
            : "border-slate-700/80 bg-slate-900/90 text-slate-200 hover:border-slate-600"
        }`}
      >
        <span className="inline-flex items-center gap-1.5 min-w-0 truncate">
          <Calendar className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
          {startDate || endDate ? (
            <span className="truncate">
              <span className="text-slate-100">{startDate || "不限"}</span>
              <span className="text-slate-500 mx-1.5">→</span>
              <span className="text-slate-100">{endDate || "最新"}</span>
            </span>
          ) : (
            <span className="text-slate-500 font-sans">点击选择起止日期区间</span>
          )}
        </span>
        {(startDate || endDate) && (
          <span
            role="button"
            tabIndex={-1}
            onClick={(e) => {
              e.stopPropagation();
              onChange("", "");
            }}
            className="text-slate-500 hover:text-slate-200 shrink-0"
            title="清空日期区间"
          >
            <X className="w-3 h-3" />
          </span>
        )}
      </button>

      {open &&
        pos &&
        createPortal(
          <div
            ref={popRef}
            style={{
              position: "fixed",
              top: pos.top,
              left: pos.left,
              width: pos.width,
              zIndex: 10020,
            }}
            className="rounded-xl border border-slate-700/80 bg-[#0b1325]/98 backdrop-blur-xl p-3 shadow-2xl shadow-black/75 ring-1 ring-cyan-400/10 space-y-2.5"
          >
            {/* Quick Range Presets */}
            <div className="flex flex-wrap items-center gap-1 border-b border-slate-800/80 pb-2">
              {[
                { label: "近30天", s: daysAgoIso(30), e: today },
                { label: "近90天", s: daysAgoIso(90), e: today },
                { label: "今年以来", s: ytdStart, e: today },
                { label: "近1年", s: daysAgoIso(365), e: today },
                { label: "近3年", s: daysAgoIso(1095), e: today },
              ].map((q) => (
                <button
                  key={q.label}
                  type="button"
                  onClick={() => applyQuick(q.s, q.e)}
                  className="px-2 py-0.5 rounded-md text-[10px] font-medium bg-slate-900 text-slate-300 border border-slate-800 hover:border-cyan-500/40 hover:text-cyan-200 transition cursor-pointer"
                >
                  {q.label}
                </button>
              ))}
            </div>

            {/* Live Selection Status Pill */}
            <div className="flex items-center justify-between text-[11px] px-1">
              <span className="font-mono-num text-slate-300">
                {draftStart || "起始日期"}
                <span className="text-slate-500 mx-1.5">→</span>
                {draftEnd || (pickingEnd ? hoverIso || "点选结束日期" : "结束日期")}
              </span>
              <span className="text-[10px] text-cyan-400">
                {pickingEnd ? "第 2 步：选结束日" : "第 1 步：选起始日"}
              </span>
            </div>

            <CalendarGrid
              viewYear={viewYear}
              viewMonth={viewMonth}
              onChangeView={(y, m) => {
                setViewYear(y);
                setViewMonth(m);
              }}
              max={today}
              selectedStart={draftStart || undefined}
              selectedEnd={draftEnd || undefined}
              hoverIso={pickingEnd ? hoverIso : null}
              onHoverIso={setHoverIso}
              onSelectIso={handleSelectIso}
            />

            <div className="flex items-center justify-between border-t border-slate-800/80 pt-2 text-[11px]">
              <button
                type="button"
                onClick={() => {
                  if (draftStart) {
                    applyQuick(draftStart, today);
                  } else {
                    applyQuick(daysAgoIso(365), today);
                  }
                }}
                className="text-cyan-400 hover:text-cyan-300 cursor-pointer"
              >
                截止今天
              </button>
              <button
                type="button"
                onClick={() => {
                  setDraftStart("");
                  setDraftEnd("");
                  setPickingEnd(false);
                  onChange("", "");
                }}
                className="text-slate-500 hover:text-slate-300 cursor-pointer"
              >
                清空
              </button>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
}
