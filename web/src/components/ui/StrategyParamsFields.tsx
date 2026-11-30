import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { RotateCcw, SlidersHorizontal, X } from "lucide-react";
import { NumberInput } from "./NumberInput";
import type { StrategyMeta, StrategyParamSpec } from "../../types/api";

export function isBooleanParamSpec(spec: StrategyParamSpec): boolean {
  return spec.type === "int" && spec.min === 0 && spec.max === 1 && spec.step === 1;
}

export function buildStrategyParamDefaults(specs: StrategyParamSpec[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const spec of specs) {
    out[spec.name] = spec.default;
  }
  return out;
}

export function countCustomizedParams(
  specs: StrategyParamSpec[],
  values: Record<string, number>
): number {
  let count = 0;
  for (const spec of specs) {
    const val = values[spec.name];
    if (val !== undefined && Number.isFinite(val) && Math.abs(val - spec.default) > 1e-9) {
      count += 1;
    }
  }
  return count;
}

interface StrategyParamsFieldsProps {
  specs: StrategyParamSpec[];
  values: Record<string, number>;
  onChange: (name: string, value: number) => void;
  columns?: 2;
  showDescriptions?: boolean;
  className?: string;
}

/**
 * Shared dynamic strategy parameter form rendered from backend `StrategyParamSpec[]`.
 * Reused across Single Backtest, Portfolio Backtest, and Live Monitor strategy modal.
 */
export function StrategyParamsFields({
  specs,
  values,
  onChange,
  showDescriptions = false,
  className = "",
}: StrategyParamsFieldsProps) {
  if (specs.length === 0) {
    return (
      <div className="rounded-lg border border-slate-800/80 bg-slate-900/50 px-3 py-4 text-center text-xs text-slate-500">
        当前策略暂无可配置参数
      </div>
    );
  }

  return (
    <div className={`grid grid-cols-1 sm:grid-cols-2 gap-2.5 ${className}`}>
      {specs.map((spec) => {
        const current = values[spec.name] ?? spec.default;
        const isBool = isBooleanParamSpec(spec);

        if (isBool) {
          const checked = current >= 1;
          return (
            <label
              key={spec.name}
              title={spec.description}
              className={`flex items-center justify-between gap-2 rounded-lg border px-2.5 py-2 transition cursor-pointer select-none ${
                checked
                  ? "border-cyan-500/40 bg-cyan-500/8 text-slate-100"
                  : "border-slate-700/80 bg-slate-900/90 text-slate-400 hover:border-slate-600"
              }`}
            >
              <div className="min-w-0">
                <div className="text-[11px] font-medium truncate text-slate-200">{spec.label}</div>
                {showDescriptions && spec.description ? (
                  <div className="text-[10px] text-slate-400 line-clamp-2 mt-0.5 leading-snug">
                    {spec.description}
                  </div>
                ) : (
                  <div className="text-[10px] text-slate-500 mt-0.5">
                    {checked ? "已启用" : "已关闭"}
                  </div>
                )}
              </div>
              <input
                type="checkbox"
                checked={checked}
                onChange={(e) => onChange(spec.name, e.target.checked ? 1 : 0)}
                className="h-4 w-4 shrink-0 rounded border-slate-600 bg-slate-950 accent-cyan-400 cursor-pointer"
              />
            </label>
          );
        }

        return (
          <div key={spec.name}>
            <label
              className="block text-[11px] text-slate-400 mb-1 truncate"
              title={spec.description}
            >
              {spec.label}
            </label>
            <NumberInput
              min={spec.min}
              max={spec.max}
              step={spec.step}
              fallback={spec.default}
              value={current}
              onChange={(v) => onChange(spec.name, spec.type === "int" ? Math.round(v) : v)}
              ariaLabel={spec.label}
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
            />
            {showDescriptions && spec.description && (
              <p className="mt-1 text-[10px] text-slate-500 leading-snug">{spec.description}</p>
            )}
          </div>
        );
      })}
    </div>
  );
}

interface StrategyParamsModalProps {
  open: boolean;
  strategy: StrategyMeta | null;
  values: Record<string, number>;
  onClose: () => void;
  onApply: (nextValues: Record<string, number>) => void;
}

export function StrategyParamsModal({
  open,
  strategy,
  values,
  onClose,
  onApply,
}: StrategyParamsModalProps) {
  const [draft, setDraft] = useState<Record<string, number>>({});

  useEffect(() => {
    if (!open || !strategy) return;
    const defaults = buildStrategyParamDefaults(strategy.params);
    setDraft({ ...defaults, ...values });
  }, [open, strategy, values]);

  useEffect(() => {
    if (!open) return;
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [open, onClose]);

  if (!open || !strategy) return null;

  const customizedCount = countCustomizedParams(strategy.params, draft);

  return createPortal(
    <div
      className="fixed inset-0 z-[10000] flex items-center justify-center bg-black/70 backdrop-blur-sm p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`配置策略参数 · ${strategy.display_name}`}
        className="w-full max-w-2xl max-h-[85vh] flex flex-col rounded-2xl border border-slate-700/80 bg-[#0d1424] shadow-2xl shadow-black/80 overflow-hidden"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-slate-800/80 px-5 py-4">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <SlidersHorizontal className="w-4 h-4 text-cyan-400 shrink-0" />
              <h3 className="text-sm font-semibold text-slate-100">
                配置策略参数 · {strategy.display_name}
              </h3>
              <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono-num text-slate-400">
                {strategy.type}
              </span>
            </div>
            {strategy.description && (
              <p className="mt-1 text-xs text-slate-400 leading-relaxed">{strategy.description}</p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭弹窗"
            className="rounded-lg p-1 text-slate-400 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer shrink-0"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="overflow-y-auto px-5 py-4 flex-1">
          <StrategyParamsFields
            specs={strategy.params}
            values={draft}
            showDescriptions
            onChange={(name, val) => setDraft((prev) => ({ ...prev, [name]: val }))}
          />
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 bg-slate-950/60 px-5 py-3">
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => setDraft(buildStrategyParamDefaults(strategy.params))}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-300 hover:text-slate-100 hover:border-slate-600 transition cursor-pointer"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              恢复默认
            </button>
            <span className="text-[11px] text-slate-500">
              {customizedCount > 0 ? `已自定义 ${customizedCount} 项参数` : "当前全部为默认值"}
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-700 bg-slate-900 px-3.5 py-1.5 text-xs text-slate-300 hover:text-slate-100 transition cursor-pointer"
            >
              取消
            </button>
            <button
              type="button"
              onClick={() => {
                onApply(draft);
                onClose();
              }}
              className="rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-1.5 text-xs font-semibold text-slate-950 hover:brightness-110 transition cursor-pointer"
            >
              确定应用
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
