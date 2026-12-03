import { useMemo } from "react";
import type { RecentSymbolItem } from "../../hooks/useRecentSymbols";
import { RecentChips } from "./RecentChips";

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
  const activeKey = (activeSymbol ?? "").trim().toUpperCase();
  const chipItems = useMemo(
    () =>
      items.map((item) => {
        const displayName = symbolNames?.[item.symbol] || item.name || "";
        return displayName
          ? { value: item.symbol, label: displayName, sublabel: item.symbol }
          : { value: item.symbol, label: item.symbol };
      }),
    [items, symbolNames]
  );

  return (
    <RecentChips
      items={chipItems}
      activeValue={activeKey}
      onSelect={onSelect}
      onRemove={onRemove}
      label={label}
      compact={compact}
      className={className}
      removeAriaPrefix="移除历史标的"
    />
  );
}
