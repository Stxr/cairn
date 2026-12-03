import { Clock, X } from "lucide-react";
import type { RecentSymbolItem } from "../../hooks/useRecentSymbols";

interface RecentSymbolChipsProps {
  items: RecentSymbolItem[];
  activeSymbol?: string;
  symbolNames?: Record<string, string>;
  onSelect: (symbol: string) => void;
  onRemove?: (symbol: string) => void;
  label?: string;
  compact?: boolean;
  className?: string;
}

export function RecentSymbolChips({
  items,
  activeSymbol,
  symbolNames,
  onSelect,
  onRemove,
  label,
  compact = false,
  className = "",
}: RecentSymbolChipsProps) {
  if (items.length === 0) return null;

  const activeKey = (activeSymbol ?? "").trim().toUpperCase();

  return (
    <div className={`flex flex-wrap items-center gap-1.5 ${className}`}>
      {label ? (
        <span className="inline-flex items-center gap-1 text-[11px] text-slate-500 mr-0.5 select-none">
          <Clock className="w-3 h-3 text-slate-500/80" />
          {label}
        </span>
      ) : null}
      {items.map((item) => {
        const isActive = activeKey === item.symbol;
        const displayName = symbolNames?.[item.symbol] || item.name || "";
        return (
          <span
            key={item.symbol}
            className={`group inline-flex items-center rounded border transition ${
              compact ? "text-[10px]" : "text-[11px] rounded-md"
            } ${
              isActive
                ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/45"
                : "bg-slate-900/70 text-slate-300 border-slate-800 hover:text-slate-100 hover:border-slate-700"
            }`}
          >
            <button
              type="button"
              onClick={() => onSelect(item.symbol)}
              className={`inline-flex items-center gap-1 font-mono-num cursor-pointer ${
                compact ? "px-2 py-0.5" : "px-2 py-0.5"
              } ${onRemove ? "pr-1" : ""}`}
            >
              {displayName ? (
                <>
                  <span className="font-sans">{displayName}</span>
                  <span
                    className={`font-mono-num ${
                      isActive ? "text-cyan-300/85" : "text-slate-500"
                    }`}
                  >
                    {item.symbol}
                  </span>
                </>
              ) : (
                <span>{item.symbol}</span>
              )}
            </button>
            {onRemove && (
              <button
                type="button"
                aria-label={`移除历史标的 ${item.symbol}`}
                title={`移除 ${item.symbol}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onRemove(item.symbol);
                }}
                className={`px-1 py-0.5 cursor-pointer transition ${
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
