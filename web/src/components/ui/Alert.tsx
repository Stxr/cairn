import type { ReactNode } from "react";
import { AlertTriangle, CheckCircle2, Info, X, XCircle } from "lucide-react";

export type FeedbackTone = "success" | "info" | "warning" | "error";

export interface FeedbackToneMeta {
  icon: typeof CheckCircle2;
  /** Inline alert surface classes */
  alertSurface: string;
  /** Toast card surface & border classes */
  toastBorder: string;
  /** Left vertical accent bar color */
  accentBar: string;
  /** Subtle icon badge background & color */
  iconBadge: string;
  /** Raw icon color for inline alerts */
  iconColor: string;
  /** Primary title color */
  titleColor: string;
  /** Body text color */
  bodyColor: string;
  /** Default auto-dismiss duration in ms */
  defaultDurationMs: number;
  /** ARIA live politeness */
  ariaRole: "status" | "alert";
  ariaLive: "polite" | "assertive";
}

export const FEEDBACK_TONE_META: Record<FeedbackTone, FeedbackToneMeta> = {
  success: {
    icon: CheckCircle2,
    alertSurface: "border-emerald-500/30 bg-emerald-500/10 text-emerald-200",
    toastBorder: "border-emerald-500/35",
    accentBar: "bg-emerald-400",
    iconBadge: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    iconColor: "text-emerald-400",
    titleColor: "text-emerald-100",
    bodyColor: "text-slate-200/95",
    defaultDurationMs: 3600,
    ariaRole: "status",
    ariaLive: "polite",
  },
  info: {
    icon: Info,
    alertSurface: "border-cyan-500/30 bg-cyan-500/10 text-cyan-100",
    toastBorder: "border-cyan-500/35",
    accentBar: "bg-cyan-400",
    iconBadge: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
    iconColor: "text-cyan-400",
    titleColor: "text-cyan-100",
    bodyColor: "text-slate-200/95",
    defaultDurationMs: 3600,
    ariaRole: "status",
    ariaLive: "polite",
  },
  warning: {
    icon: AlertTriangle,
    alertSurface: "border-amber-500/30 bg-amber-500/10 text-amber-200",
    toastBorder: "border-amber-500/35",
    accentBar: "bg-amber-400",
    iconBadge: "bg-amber-500/15 text-amber-300 border-amber-500/30",
    iconColor: "text-amber-400",
    titleColor: "text-amber-100",
    bodyColor: "text-slate-200/95",
    defaultDurationMs: 5000,
    ariaRole: "alert",
    ariaLive: "polite",
  },
  error: {
    icon: XCircle,
    alertSurface: "border-rose-500/35 bg-rose-500/10 text-rose-200",
    toastBorder: "border-rose-500/40",
    accentBar: "bg-rose-400",
    iconBadge: "bg-rose-500/15 text-rose-300 border-rose-500/30",
    iconColor: "text-rose-400",
    titleColor: "text-rose-100",
    bodyColor: "text-slate-200/95",
    defaultDurationMs: 6000,
    ariaRole: "alert",
    ariaLive: "assertive",
  },
};

export interface AlertProps {
  tone?: FeedbackTone;
  title?: ReactNode;
  children: ReactNode;
  icon?: ReactNode;
  action?: ReactNode;
  dismissible?: boolean;
  onDismiss?: () => void;
  compact?: boolean;
  className?: string;
}

/**
 * Unified inline contextual notice banner for persistent page-level state
 * (e.g. external monitor read-only lock, multi-year backfill hints, form errors).
 * For transient action feedback, use `toast.*` from `./Toast` instead.
 */
export function Alert({
  tone = "info",
  title,
  children,
  icon,
  action,
  dismissible = false,
  onDismiss,
  compact = false,
  className = "",
}: AlertProps) {
  const meta = FEEDBACK_TONE_META[tone];
  const DefaultIcon = meta.icon;

  return (
    <div
      role={meta.ariaRole}
      className={`flex items-start gap-2.5 border leading-relaxed ${
        compact ? "rounded-lg px-3 py-2 text-[11px]" : "rounded-xl px-3.5 py-2.5 text-xs"
      } ${meta.alertSurface} ${className}`}
    >
      <span className={`shrink-0 ${compact ? "mt-0.5" : "mt-0.5"} ${meta.iconColor}`}>
        {icon ?? <DefaultIcon className={compact ? "w-3.5 h-3.5" : "w-4 h-4"} />}
      </span>

      <div className="min-w-0 flex-1 space-y-0.5">
        {title && <div className="font-semibold text-current">{title}</div>}
        <div className="break-words">{children}</div>
      </div>

      {action && <div className="shrink-0 self-center">{action}</div>}

      {dismissible && onDismiss && (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="关闭提示"
          className="shrink-0 -mr-1 -mt-0.5 rounded-md p-1 text-current/70 hover:text-current hover:bg-white/10 transition cursor-pointer"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      )}
    </div>
  );
}
