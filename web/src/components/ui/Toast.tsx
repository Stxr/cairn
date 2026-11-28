import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { FEEDBACK_TONE_META, type FeedbackTone } from "./Alert";

export interface ToastAction {
  label: string;
  onClick: () => void;
}

export interface ToastOptions {
  /** Optional custom ID; pushing with an existing ID updates & resets that toast in place. */
  id?: string;
  /** Optional concise heading displayed above the message. */
  title?: string;
  /** Optional secondary detail line displayed below the primary message. */
  description?: string;
  /** Auto-dismiss delay in ms. Pass `0` to keep open until manually dismissed. */
  duration?: number;
  /** Optional inline action button inside the toast. */
  action?: ToastAction;
}

interface ToastRecord {
  id: string;
  tone: FeedbackTone;
  message: string;
  title?: string;
  description?: string;
  duration: number;
  action?: ToastAction;
  createdAt: number;
  /** Incremented whenever a duplicate toast refreshes its timer. */
  revision: number;
  closing: boolean;
}

const MAX_VISIBLE_TOASTS = 5;
const EXIT_ANIMATION_MS = 180;

type Listener = (items: ToastRecord[]) => void;

let seq = 0;
let records: ToastRecord[] = [];
const listeners = new Set<Listener>();
const exitTimers = new Map<string, number>();

function emit() {
  const snapshot = records;
  for (const listener of listeners) {
    listener(snapshot);
  }
}

function subscribe(listener: Listener): () => void {
  listeners.add(listener);
  listener(records);
  return () => {
    listeners.delete(listener);
  };
}

function removeImmediately(id: string) {
  const existingTimer = exitTimers.get(id);
  if (existingTimer !== undefined) {
    window.clearTimeout(existingTimer);
    exitTimers.delete(id);
  }
  const next = records.filter((t) => t.id !== id);
  if (next.length !== records.length) {
    records = next;
    emit();
  }
}

function dismissToast(id: string) {
  const target = records.find((t) => t.id === id);
  if (!target || target.closing) return;

  records = records.map((t) => (t.id === id ? { ...t, closing: true } : t));
  emit();

  const timer = window.setTimeout(() => {
    exitTimers.delete(id);
    removeImmediately(id);
  }, EXIT_ANIMATION_MS);
  exitTimers.set(id, timer);
}

function clearToasts() {
  for (const timer of exitTimers.values()) {
    window.clearTimeout(timer);
  }
  exitTimers.clear();
  if (records.length > 0) {
    records = [];
    emit();
  }
}

function pushToast(tone: FeedbackTone, message: string, options: ToastOptions = {}): string {
  const cleanMessage = message.trim();
  if (!cleanMessage) return "";

  const meta = FEEDBACK_TONE_META[tone];
  const duration = options.duration ?? meta.defaultDurationMs;
  const now = Date.now();

  // Deduplicate by explicit ID or matching active (tone, title, message, description)
  const existing = records.find(
    (t) =>
      !t.closing &&
      ((options.id && t.id === options.id) ||
        (!options.id &&
          t.tone === tone &&
          t.message === cleanMessage &&
          (t.title ?? "") === (options.title ?? "") &&
          (t.description ?? "") === (options.description ?? "")))
  );

  if (existing) {
    records = records.map((t) =>
      t.id === existing.id
        ? {
            ...t,
            tone,
            message: cleanMessage,
            title: options.title,
            description: options.description,
            duration,
            action: options.action,
            createdAt: now,
            revision: t.revision + 1,
          }
        : t
    );
    emit();
    return existing.id;
  }

  const id = options.id ?? `cairn-toast-${++seq}-${now}`;
  const nextItem: ToastRecord = {
    id,
    tone,
    message: cleanMessage,
    title: options.title,
    description: options.description,
    duration,
    action: options.action,
    createdAt: now,
    revision: 0,
    closing: false,
  };

  let nextList = [...records, nextItem];
  // Cap visible toasts by evicting oldest active entries first
  const activeCount = nextList.filter((t) => !t.closing).length;
  if (activeCount > MAX_VISIBLE_TOASTS) {
    let toDrop = activeCount - MAX_VISIBLE_TOASTS;
    nextList = nextList.filter((t) => {
      if (toDrop > 0 && !t.closing) {
        toDrop -= 1;
        return false;
      }
      return true;
    });
  }

  records = nextList;
  emit();
  return id;
}

/**
 * Global unified Toast API — callable from any React component, modal, or helper.
 *
 * Examples:
 * - `toast.success("已添加 AAPL.US 至 US 观察池")`
 * - `toast.info("DIA.US 道琼斯ETF-SPDR 已在 US 观察池中")`
 * - `toast.warning("请先选择自定义起始日期")`
 * - `toast.error("同步失败", { description: err.message })`
 */
export const toast = {
  show: (tone: FeedbackTone, message: string, options?: ToastOptions) =>
    pushToast(tone, message, options),
  success: (message: string, options?: ToastOptions) => pushToast("success", message, options),
  info: (message: string, options?: ToastOptions) => pushToast("info", message, options),
  warning: (message: string, options?: ToastOptions) => pushToast("warning", message, options),
  error: (message: string, options?: ToastOptions) => pushToast("error", message, options),
  dismiss: dismissToast,
  clear: clearToasts,
};

function ToastCard({ item }: { item: ToastRecord }) {
  const meta = FEEDBACK_TONE_META[item.tone];
  const Icon = meta.icon;

  const [paused, setPaused] = useState(false);
  const remainingRef = useRef<number>(item.duration);
  const startedAtRef = useRef<number>(Date.now());

  // Reset countdown whenever toast is created or refreshed via deduplication
  useEffect(() => {
    remainingRef.current = item.duration;
    startedAtRef.current = Date.now();
  }, [item.id, item.duration, item.revision]);

  // Manage pause-aware auto-dismiss timer
  useEffect(() => {
    if (item.closing || item.duration <= 0) return;
    if (paused) return;

    startedAtRef.current = Date.now();
    const delay = Math.max(0, remainingRef.current);
    const timer = window.setTimeout(() => {
      dismissToast(item.id);
    }, delay);

    return () => {
      window.clearTimeout(timer);
      const elapsed = Date.now() - startedAtRef.current;
      remainingRef.current = Math.max(0, remainingRef.current - elapsed);
    };
  }, [item.id, item.duration, item.revision, item.closing, paused]);

  return (
    <div
      role={meta.ariaRole}
      aria-live={meta.ariaLive}
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
      onFocus={() => setPaused(true)}
      onBlur={() => setPaused(false)}
      className={`pointer-events-auto relative overflow-hidden rounded-xl border bg-[#0d1526]/95 backdrop-blur-xl shadow-2xl shadow-black/65 ring-1 ring-white/5 transition-all ${
        meta.toastBorder
      } ${item.closing ? "cairn-toast-out" : "cairn-toast-in"}`}
    >
      {/* Left semantic accent rail */}
      <span
        aria-hidden="true"
        className={`absolute inset-y-0 left-0 w-[3px] ${meta.accentBar}`}
      />

      <div className="flex items-start gap-2.5 pl-4 pr-3 py-3">
        <span
          className={`mt-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-lg border ${meta.iconBadge}`}
        >
          <Icon className="w-3.5 h-3.5" />
        </span>

        <div className="min-w-0 flex-1 space-y-0.5 pt-0.5">
          {item.title && (
            <div className={`text-xs font-semibold leading-snug ${meta.titleColor}`}>
              {item.title}
            </div>
          )}
          <div className={`text-xs leading-relaxed break-words ${meta.bodyColor}`}>
            {item.message}
          </div>
          {item.description && (
            <div className="text-[11px] leading-relaxed text-slate-400 break-words pt-0.5">
              {item.description}
            </div>
          )}
          {item.action && (
            <div className="pt-1.5">
              <button
                type="button"
                onClick={() => {
                  item.action?.onClick();
                  dismissToast(item.id);
                }}
                className="text-[11px] font-semibold text-cyan-300 hover:text-cyan-200 underline underline-offset-2 cursor-pointer"
              >
                {item.action.label}
              </button>
            </div>
          )}
        </div>

        <button
          type="button"
          onClick={() => dismissToast(item.id)}
          aria-label="关闭提示"
          className="shrink-0 rounded-md p-1 text-slate-500 hover:text-slate-100 hover:bg-slate-800/80 transition cursor-pointer"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  );
}

/**
 * Mount once at the root of the application (in `App.tsx`).
 * Renders stacked toasts into `document.body` so they float cleanly above sticky headers,
 * modals, and drawers without causing layout shift.
 */
export function ToastViewport() {
  const [items, setItems] = useState<ToastRecord[]>(() => records);

  useEffect(() => subscribe(setItems), []);

  if (typeof document === "undefined" || items.length === 0) return null;

  return createPortal(
    <div
      aria-label="系统通知"
      className="fixed top-[4.5rem] right-4 sm:right-6 z-[10000] pointer-events-none flex flex-col gap-2.5 w-[min(25rem,calc(100vw-2rem))]"
    >
      {items.map((item) => (
        <ToastCard key={item.id} item={item} />
      ))}
    </div>,
    document.body
  );
}
