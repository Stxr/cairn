import { useEffect, useState } from "react";

interface NumberInputProps {
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  step?: number;
  fallback?: number;
  disabled?: boolean;
  className?: string;
  ariaLabel?: string;
}

export function NumberInput({
  value,
  onChange,
  min,
  max,
  step,
  fallback,
  disabled = false,
  className = "",
  ariaLabel,
}: NumberInputProps) {
  const [draft, setDraft] = useState<string>(() => String(value));
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    if (!focused) {
      setDraft(String(value));
    }
  }, [value, focused]);

  const clamp = (n: number): number => {
    let out = n;
    if (min !== undefined && out < min) out = min;
    if (max !== undefined && out > max) out = max;
    return out;
  };

  return (
    <input
      type="number"
      min={min}
      max={max}
      step={step}
      value={draft}
      disabled={disabled}
      aria-label={ariaLabel}
      onFocus={() => setFocused(true)}
      onChange={(e) => {
        const raw = e.target.value;
        setDraft(raw);
        if (raw.trim() === "") return;
        const parsed = Number(raw);
        if (!Number.isFinite(parsed)) return;
        if (min !== undefined && parsed < min) return;
        if (max !== undefined && parsed > max) return;
        onChange(parsed);
      }}
      onBlur={() => {
        setFocused(false);
        const parsed = draft.trim() === "" ? NaN : Number(draft);
        const committed = Number.isFinite(parsed)
          ? clamp(parsed)
          : clamp(fallback ?? value);
        setDraft(String(committed));
        if (!Object.is(committed, value)) {
          onChange(committed);
        }
      }}
      className={className}
    />
  );
}
