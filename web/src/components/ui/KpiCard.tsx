import type { ReactNode } from "react";

interface KpiCardProps {
  label: string;
  value: string;
  sublabel?: string;
  tone?: "neutral" | "positive" | "negative" | "accent" | "warning";
  icon?: ReactNode;
}

const TONE_MAP = {
  neutral: "text-slate-100",
  positive: "text-emerald-400",
  negative: "text-rose-400",
  accent: "text-cyan-300",
  warning: "text-amber-300",
};

export function KpiCard({ label, value, sublabel, tone = "neutral", icon }: KpiCardProps) {
  return (
    <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-4 py-3.5 transition hover:border-slate-700/90">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium uppercase tracking-wider text-slate-400">{label}</span>
        {icon && <span className="text-slate-500">{icon}</span>}
      </div>
      <div className={`mt-1.5 text-xl font-semibold font-mono-num tracking-tight ${TONE_MAP[tone]}`}>
        {value}
      </div>
      {sublabel && (
        <div className="mt-1 text-[11px] text-slate-500 font-mono-num truncate" title={sublabel}>
          {sublabel}
        </div>
      )}
    </div>
  );
}
