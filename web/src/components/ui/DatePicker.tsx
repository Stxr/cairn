import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useClickAway, useKeyPress } from "ahooks";
import {
  Calendar,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  X,
} from "lucide-react";
import {
  ISO_DATE_FORMAT,
  dayjs,
  daysAgoIso,
  parseIsoDate,
  todayIso,
  ytdStartIso,
} from "../../lib/date";

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"];

function buildMonthGrid(year: number, monthIdx: number): { iso: string; day: number; inMonth: boolean }[] {
  const firstOfMonth = dayjs(new Date(year, monthIdx, 1));
  // Monday = 0 .. Sunday = 6
  const startDow = (firstOfMonth.day() + 6) % 7;
  const startDate = firstOfMonth.subtract(startDow, "day");
  const cells: { iso: string; day: number; inMonth: boolean }[] = [];
  for (let i = 0; i < 42; i++) {
    const cur = startDate.add(i, "day");
    cells.push({
      iso: cur.format(ISO_DATE_FORMAT),
      day: cur.date(),
      inMonth: cur.month() === monthIdx,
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
  activeField?: "start" | "end";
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
  activeField,
  hoverIso,
  onHoverIso,
  onSelectIso,
}: CalendarGridProps) {
  const [mode, setMode] = useState<"day" | "month">("day");
  const cells = useMemo(() => buildMonthGrid(viewYear, viewMonth), [viewYear, viewMonth]);
  const today = todayIso();

  const shiftMonth = (delta: number) => {
    const d = dayjs(new Date(viewYear, viewMonth, 1)).add(delta, "month");
    onChangeView(d.year(), d.month());
  };

  // Compute visual preview range: when hovering, preview updating the currently active endpoint
  const rangeBounds = useMemo(() => {
    let effStart = selectedStart || "";
    let effEnd = selectedEnd || "";
    if (hoverIso && activeField === "start") {
      effStart = hoverIso;
    } else if (hoverIso && activeField === "end") {
      effEnd = hoverIso;
    } else if (hoverIso && effStart && !effEnd) {
      effEnd = hoverIso;
    }
    if (!effStart && !effEnd) return null;
    if (effStart && !effEnd) return { a: effStart, b: effStart };
    if (!effStart && effEnd) return { a: effEnd, b: effEnd };
    return effStart <= effEnd ? { a: effStart, b: effEnd } : { a: effEnd, b: effStart };
  }, [selectedStart, selectedEnd, activeField, hoverIso]);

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
          {viewYear} 年 {String(viewMonth + 1).padStart(2, "0")} 月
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
  const anchorDate = parseIsoDate(value) ?? parseIsoDate(max ?? "") ?? dayjs();
  const [viewYear, setViewYear] = useState(anchorDate.year());
  const [viewMonth, setViewMonth] = useState(anchorDate.month());

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const pos = usePopoverPos(triggerRef, open, 276, 310, align);

  useEffect(() => {
    if (!open) return;
    const d = parseIsoDate(value) ?? parseIsoDate(max ?? "") ?? dayjs();
    setViewYear(d.year());
    setViewMonth(d.month());
  }, [open, value, max]);

  useClickAway(() => setOpen(false), [triggerRef, popRef], {
    eventName: "mousedown",
    enabled: open,
  });

  useKeyPress("esc", () => {
    if (open) setOpen(false);
  });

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
  const [activeField, setActiveField] = useState<"start" | "end">("start");
  const [draftStart, setDraftStart] = useState(startDate);
  const [draftEnd, setDraftEnd] = useState(endDate);
  const [startInput, setStartInput] = useState(startDate);
  const [endInput, setEndInput] = useState(endDate);
  const [hoverIso, setHoverIso] = useState<string | null>(null);

  const initDate = parseIsoDate(startDate) ?? parseIsoDate(endDate) ?? dayjs();
  const [viewYear, setViewYear] = useState(initDate.year());
  const [viewMonth, setViewMonth] = useState(initDate.month());

  const triggerRef = useRef<HTMLDivElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const pos = usePopoverPos(triggerRef, open, 316, 412, align);

  const jumpCalendarTo = (iso: string) => {
    const d = parseIsoDate(iso) ?? dayjs();
    setViewYear(d.year());
    setViewMonth(d.month());
  };

  const openForField = (field: "start" | "end") => {
    setDraftStart(startDate);
    setDraftEnd(endDate);
    setStartInput(startDate);
    setEndInput(endDate);
    setHoverIso(null);
    setActiveField(field);
    const targetIso = field === "start" ? startDate || endDate : endDate || startDate;
    jumpCalendarTo(targetIso);
    setOpen(true);
  };

  const switchField = (field: "start" | "end") => {
    setActiveField(field);
    setHoverIso(null);
    const targetIso = field === "start" ? draftStart || draftEnd : draftEnd || draftStart;
    if (targetIso) jumpCalendarTo(targetIso);
  };

  useEffect(() => {
    if (!open) return;
    setDraftStart(startDate);
    setDraftEnd(endDate);
    setStartInput(startDate);
    setEndInput(endDate);
  }, [startDate, endDate, open]);

  useClickAway(() => setOpen(false), [triggerRef, popRef], {
    eventName: "mousedown",
    enabled: open,
  });

  useKeyPress("esc", () => {
    if (open) setOpen(false);
  });

  const commitRange = (nextStart: string, nextEnd: string, closeAfter = false) => {
    let s = nextStart;
    let e = nextEnd;
    if (s && e && s > e) {
      [s, e] = [e, s];
    }
    setDraftStart(s);
    setDraftEnd(e);
    setStartInput(s);
    setEndInput(e);
    if (s && (e || allowOpenEnd)) {
      onChange(s, e);
    } else if (!s && !e) {
      onChange("", "");
    }
    if (closeAfter) setOpen(false);
  };

  const applyQuick = (s: string, e: string) => {
    setDraftStart(s);
    setDraftEnd(e);
    setStartInput(s);
    setEndInput(e);
    onChange(s, e);
    setOpen(false);
  };

  const handleSelectIso = (iso: string) => {
    if (activeField === "start") {
      if (draftEnd && iso <= draftEnd) {
        // Independently update start date while keeping end date intact
        commitRange(iso, draftEnd, false);
      } else if (draftEnd && iso > draftEnd) {
        // Start moved past old end: keep new start, clear end & focus end for easy picking
        setDraftStart(iso);
        setStartInput(iso);
        setDraftEnd("");
        setEndInput("");
        setActiveField("end");
        if (allowOpenEnd) onChange(iso, "");
      } else {
        // Fresh range selection: set start and advance focus to end
        setDraftStart(iso);
        setStartInput(iso);
        setActiveField("end");
        if (allowOpenEnd) onChange(iso, "");
      }
    } else {
      if (draftStart && iso >= draftStart) {
        // Independently update end date while keeping start date intact
        commitRange(draftStart, iso, false);
      } else if (draftStart && iso < draftStart) {
        // End chosen before start: swap smoothly so range stays valid
        commitRange(iso, draftStart, false);
      } else {
        setDraftEnd(iso);
        setEndInput(iso);
        setActiveField("start");
      }
    }
  };

  const handleManualInput = (field: "start" | "end", raw: string) => {
    const val = raw.trim();
    if (field === "start") setStartInput(val);
    else setEndInput(val);
    if (!val) {
      if (field === "start") {
        setDraftStart("");
      } else {
        setDraftEnd("");
        if (allowOpenEnd && draftStart) onChange(draftStart, "");
      }
      return;
    }
    if (val.length === 10) {
      const parsed = parseIsoDate(val);
      if (parsed) {
        const clamped = val > today ? today : val;
        jumpCalendarTo(clamped);
        if (field === "start") {
          commitRange(clamped, draftEnd, false);
        } else {
          commitRange(draftStart, clamped, false);
        }
      }
    }
  };

  const ytdStart = ytdStartIso();
  const today = todayIso();

  return (
    <div className={`relative ${className}`}>
      {/* Dual independent Start / End boxes */}
      <div
        ref={triggerRef}
        className={`w-full flex items-center gap-1 rounded-lg border p-0.5 text-xs font-mono-num transition ${
          open
            ? "border-cyan-500/80 ring-1 ring-cyan-500/25 bg-slate-900"
            : "border-slate-700/80 bg-slate-900/90 hover:border-slate-600"
        }`}
      >
        <button
          type="button"
          onClick={() => {
            if (open && activeField === "start") setOpen(false);
            else openForField("start");
          }}
          title="点击单独修改起始日期"
          className={`flex-1 min-w-0 inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-left transition cursor-pointer ${
            open && activeField === "start"
              ? "bg-cyan-500/18 text-cyan-200 ring-1 ring-cyan-500/45"
              : "text-slate-200 hover:bg-slate-800/80"
          }`}
        >
          <Calendar className="w-3.5 h-3.5 text-cyan-400 shrink-0" />
          <span className={`truncate ${startDate ? "" : "text-slate-500 font-sans"}`}>
            {startDate || "起始日期"}
          </span>
        </button>

        <span className="text-slate-500 shrink-0 select-none text-[11px]">→</span>

        <button
          type="button"
          onClick={() => {
            if (open && activeField === "end") setOpen(false);
            else openForField("end");
          }}
          title="点击单独修改截止日期"
          className={`flex-1 min-w-0 inline-flex items-center justify-center rounded-md px-2 py-1 text-center transition cursor-pointer ${
            open && activeField === "end"
              ? "bg-cyan-500/18 text-cyan-200 ring-1 ring-cyan-500/45"
              : "text-slate-200 hover:bg-slate-800/80"
          }`}
        >
          <span className={`truncate ${endDate ? "" : "text-slate-500 font-sans"}`}>
            {endDate || (allowOpenEnd ? "最新" : "截止日期")}
          </span>
        </button>

        {(startDate || endDate) && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              setDraftStart("");
              setDraftEnd("");
              setStartInput("");
              setEndInput("");
              onChange("", "");
            }}
            className="p-1 text-slate-500 hover:text-slate-200 shrink-0 cursor-pointer"
            title="清空日期区间"
          >
            <X className="w-3 h-3" />
          </button>
        )}
      </div>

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

            {/* Independent Start & End Field Selectors / Direct Inputs */}
            <div className="grid grid-cols-2 gap-1.5">
              <div
                onClick={() => switchField("start")}
                className={`rounded-lg border px-2 py-1 transition cursor-pointer ${
                  activeField === "start"
                    ? "border-cyan-500/70 bg-cyan-500/10 ring-1 ring-cyan-500/25"
                    : "border-slate-800 bg-slate-900/70 hover:border-slate-700"
                }`}
              >
                <div className="flex items-center justify-between text-[10px]">
                  <span className={activeField === "start" ? "text-cyan-300 font-medium" : "text-slate-500"}>
                    起始日
                  </span>
                  {activeField === "start" && (
                    <span className="text-[9px] text-cyan-400">正在选</span>
                  )}
                </div>
                <input
                  type="text"
                  value={startInput}
                  onFocus={() => switchField("start")}
                  onChange={(e) => handleManualInput("start", e.target.value)}
                  placeholder="YYYY-MM-DD"
                  aria-label="起始日期"
                  className="w-full bg-transparent text-[11px] font-mono-num text-slate-100 placeholder:text-slate-600 focus:outline-none mt-0.5"
                />
              </div>

              <div
                onClick={() => switchField("end")}
                className={`rounded-lg border px-2 py-1 transition cursor-pointer ${
                  activeField === "end"
                    ? "border-cyan-500/70 bg-cyan-500/10 ring-1 ring-cyan-500/25"
                    : "border-slate-800 bg-slate-900/70 hover:border-slate-700"
                }`}
              >
                <div className="flex items-center justify-between text-[10px]">
                  <span className={activeField === "end" ? "text-cyan-300 font-medium" : "text-slate-500"}>
                    截止日
                  </span>
                  {activeField === "end" && (
                    <span className="text-[9px] text-cyan-400">正在选</span>
                  )}
                </div>
                <input
                  type="text"
                  value={endInput}
                  onFocus={() => switchField("end")}
                  onChange={(e) => handleManualInput("end", e.target.value)}
                  placeholder={allowOpenEnd ? "留空=最新" : "YYYY-MM-DD"}
                  aria-label="截止日期"
                  className="w-full bg-transparent text-[11px] font-mono-num text-slate-100 placeholder:text-slate-600 focus:outline-none mt-0.5"
                />
              </div>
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
              activeField={activeField}
              hoverIso={hoverIso}
              onHoverIso={setHoverIso}
              onSelectIso={handleSelectIso}
            />

            <div className="flex items-center justify-between border-t border-slate-800/80 pt-2 text-[11px]">
              <div className="flex items-center gap-3">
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
                    setStartInput("");
                    setEndInput("");
                    setActiveField("start");
                    onChange("", "");
                  }}
                  className="text-slate-500 hover:text-slate-300 cursor-pointer"
                >
                  清空
                </button>
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                className="px-2.5 py-0.5 rounded-md bg-cyan-500/20 text-cyan-200 border border-cyan-500/40 hover:bg-cyan-500/30 transition cursor-pointer font-medium"
              >
                完成
              </button>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
}
