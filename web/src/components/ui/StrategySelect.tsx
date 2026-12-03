import { useMemo } from "react";
import { Sparkles } from "lucide-react";
import { getStrategyHelp } from "../../lib/glossary";
import type { StrategyMeta } from "../../types/api";
import { Select, type SelectOption } from "./Select";

export const RECENT_STRATEGIES_STORAGE_KEY = "cairn.recent.strategies.v1";

type StrategyChoice = Pick<StrategyMeta, "type" | "display_name" | "category" | "description">;

const CATEGORY_ORDER: Record<string, number> = {
  macro: 0,
  volume_price: 1,
  ai: 2,
  classic: 3,
};

function categoryHint(category?: string): string {
  if (category === "macro") return "宏观";
  if (category === "volume_price") return "量价";
  if (category === "ai") return "AI";
  return "经典";
}

function categoryKeywords(category?: string): string {
  if (category === "macro") return "宏观资金 macro";
  if (category === "volume_price") return "量价结合 volume price";
  if (category === "ai") return "AI 融合 智能";
  return "经典技术 classic";
}

export function buildStrategySelectOptions(strategies: StrategyChoice[]): SelectOption<string>[] {
  const ordered = [...strategies].sort(
    (a, b) =>
      (CATEGORY_ORDER[a.category ?? "classic"] ?? 9) -
      (CATEGORY_ORDER[b.category ?? "classic"] ?? 9)
  );
  return ordered.map((s) => ({
    value: s.type,
    label: s.display_name,
    hint: categoryHint(s.category),
    keywords: `${s.type} ${categoryKeywords(s.category)} ${s.description ?? ""}`,
    icon:
      s.category === "ai" ? (
        <Sparkles className="w-3.5 h-3.5 text-indigo-300 shrink-0" />
      ) : undefined,
    help: getStrategyHelp(s.type, s.display_name, s.description),
  }));
}

interface StrategySelectProps {
  value: string;
  strategies: StrategyChoice[];
  onChange: (strategyType: string) => void;
  disabled?: boolean;
  className?: string;
  buttonClassName?: string;
  ariaLabel?: string;
  recentStorageKey?: string;
  maxRecent?: number;
  recentCompact?: boolean;
}

/**
 * Unified searchable strategy template picker with shared MRU history chips.
 */
export function StrategySelect({
  value,
  strategies,
  onChange,
  disabled = false,
  className = "",
  buttonClassName = "",
  ariaLabel = "策略模板",
  recentStorageKey = RECENT_STRATEGIES_STORAGE_KEY,
  maxRecent = 5,
  recentCompact = false,
}: StrategySelectProps) {
  const options = useMemo(() => buildStrategySelectOptions(strategies), [strategies]);

  return (
    <Select
      value={value}
      options={options}
      onChange={onChange}
      disabled={disabled}
      searchable
      recentStorageKey={recentStorageKey}
      maxRecent={maxRecent}
      recentCompact={recentCompact}
      showRecentHint={false}
      placeholder="搜索策略名称、类型或分类..."
      searchPlaceholder="输入策略名称 / 关键词（如 宏观、量价、MACD）..."
      emptyText="未找到匹配策略"
      className={className}
      buttonClassName={buttonClassName}
      ariaLabel={ariaLabel}
    />
  );
}
