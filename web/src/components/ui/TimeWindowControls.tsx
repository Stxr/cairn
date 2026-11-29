import type { ReactNode } from "react";
import { DateRangePicker } from "./DatePicker";
import { Select, type SelectOption } from "./Select";

export interface TimeWindowQuery {
  valid: boolean;
  days: number | null;
  start: string | null;
  end: string | null;
}

/**
 * Uniformly resolve preset / custom date-range inputs into API query parameters.
 */
export function resolveTimeWindowQuery(
  daysPreset: string,
  startDate: string,
  endDate: string
): TimeWindowQuery {
  if (daysPreset === "custom") {
    if (!startDate) {
      return { valid: false, days: null, start: null, end: null };
    }
    return {
      valid: true,
      days: null,
      start: startDate,
      end: endDate || null,
    };
  }
  if (daysPreset === "all") {
    return { valid: true, days: null, start: null, end: null };
  }
  const parsed = Number(daysPreset);
  return {
    valid: true,
    days: Number.isFinite(parsed) && parsed > 0 ? parsed : null,
    start: null,
    end: null,
  };
}

interface TimeWindowSelectProps<T extends string = string> {
  label?: string;
  labelClassName?: string;
  value: T;
  options: SelectOption<T>[];
  onChange: (value: T) => void;
  className?: string;
  buttonClassName?: string;
  ariaLabel?: string;
}

/**
 * Standardized time-window dropdown control used across Research, Backtest, Compare, Grid, and Sync views.
 */
export function TimeWindowSelect<T extends string = string>({
  label,
  labelClassName = "block text-[11px] font-medium text-slate-400 mb-1",
  value,
  options,
  onChange,
  className,
  buttonClassName = "px-2.5 py-1.5",
  ariaLabel = "时间窗口",
}: TimeWindowSelectProps<T>) {
  return (
    <div className={className}>
      {label && <label className={labelClassName}>{label}</label>}
      <Select
        value={value}
        options={options}
        onChange={onChange}
        buttonClassName={buttonClassName}
        ariaLabel={ariaLabel}
      />
    </div>
  );
}

interface CustomDateRangeRowProps {
  visible: boolean;
  startDate: string;
  endDate: string;
  onChange: (start: string, end: string) => void;
  label?: string;
  layout?: "bar" | "stacked";
  allowOpenEnd?: boolean;
  hint?: ReactNode;
}

/**
 * Standardized conditional custom date-range picker shown when a time-window selector is set to "custom".
 */
export function CustomDateRangeRow({
  visible,
  startDate,
  endDate,
  onChange,
  label = "自定义起止区间",
  layout = "stacked",
  allowOpenEnd = false,
  hint,
}: CustomDateRangeRowProps) {
  if (!visible) return null;

  if (layout === "bar") {
    return (
      <div className="flex flex-wrap items-center gap-3 rounded-lg border border-slate-800 bg-slate-900/50 px-3 py-2 text-xs">
        <span className="text-[11px] font-medium text-slate-400">{label}</span>
        <DateRangePicker
          className="w-64"
          allowOpenEnd={allowOpenEnd}
          startDate={startDate}
          endDate={endDate}
          onChange={onChange}
        />
        {hint && <span className="text-[11px] text-slate-500">{hint}</span>}
      </div>
    );
  }

  return (
    <div>
      <label className="block text-[11px] text-slate-400 mb-1">{label}</label>
      <DateRangePicker
        allowOpenEnd={allowOpenEnd}
        startDate={startDate}
        endDate={endDate}
        onChange={onChange}
      />
      {hint && <p className="mt-1 text-[10px] text-slate-500">{hint}</p>}
    </div>
  );
}
