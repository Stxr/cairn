import { Clock, X } from "lucide-react";

export interface RecentChipItem {
  value: string;
  label: string;
  sublabel?: string;
}

interface RecentChipsProps {
  items: RecentChipItem[];
  activeValue?: string;
  onSelect: (value: string) => void;
  onRemove?: (value: string) => void;
  label?: string;
  compact?: boolean;
  className?: string;
  removeAriaPrefix?: string;
}

/**
 * Shared MRU history pill strip used beneath searchable selectors (symbols, strategies, AI models, etc.).
 */
export function RecentChips({
  items,
  activeValue,
  onSelect,
  onRemove,
  label,
  compact = false,
  className = "",
  removeAriaPrefix = "移除历史记录",
}: RecentChipsProps) {
  if (items.length === 0) return null;

  const activeKey = (activeValue ?? "").trim();

  return (
    <div className={`flex flex-wrap items-center gap-1.5 ${className}`}>
      {label ? (
        <span className="inline-flex items-center gap-1 text-[11px] text-slate-500 mr-0.5 select-none">
          <Clock className="w-3 h-3 text-slate-500/80" />
          {label}
        </span>
      ) : null}
      {items.map((item) => {
        const isActive = activeKey === item.value;
        return (
          <span
            key={item.value}
            className={`group inline-flex items-center border transition max-w-full ${
              compact ? "text-[10px] rounded" : "text-[11px] rounded-md"
            } ${
              isActive
                ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/45"
                : "bg-slate-900/70 text-slate-300 border-slate-800 hover:text-slate-100 hover:border-slate-700"
            }`}
          >
            <button
              type="button"
              onClick={() => onSelect(item.value)}
              className={`inline-flex items-center gap-1 cursor-pointer min-w-0 ${
                compact ? "px-1.5 py-0.5" : "px-2 py-0.5"
              } ${onRemove ? "pr-1" : ""}`}
            >
              <span className="font-sans truncate max-w-[180px]">{item.label}</span>
              {item.sublabel && (
                <span
                  className={`font-mono-num shrink-0 ${
                    isActive ? "text-cyan-300/85" : "text-slate-500"
                  }`}
                >
                  {item.sublabel}
                </span>
              )}
            </button>
            {onRemove && (
              <button
                type="button"
                aria-label={`${removeAriaPrefix} ${item.label}`}
                title={`移除 ${item.label}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onRemove(item.value);
                }}
                className={`px-1 py-0.5 cursor-pointer transition shrink-0 ${
                  isActive
                    ? "text-cyan-300/60 hover:text-cyan-100"
                    : "text-slate-600 hover:text-slate-200"
                }`}
              >
                <X className="w-2.5 h-2.5" />
              </button>
            )}
          </span>
        );
      })}
    </div>
  );
}
