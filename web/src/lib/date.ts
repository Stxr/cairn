import dayjs, { type Dayjs } from "dayjs";
import customParseFormat from "dayjs/plugin/customParseFormat";
import timezone from "dayjs/plugin/timezone";
import utc from "dayjs/plugin/utc";

dayjs.extend(utc);
dayjs.extend(timezone);
dayjs.extend(customParseFormat);

export { dayjs };
export type { Dayjs };

export const ISO_DATE_FORMAT = "YYYY-MM-DD";
export const DISPLAY_TIMEZONE = "Asia/Shanghai";
export const DISPLAY_TIMEZONE_LABEL = "北京时间";
const WEEKDAY_CN = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"] as const;

export function isValidIsoDate(raw: unknown): raw is string {
  return typeof raw === "string" && dayjs(raw, ISO_DATE_FORMAT, true).isValid();
}

export function parseIsoDate(raw: string | null | undefined): Dayjs | null {
  if (!raw || raw.length < 10) return null;
  const parsed = dayjs(raw.slice(0, 10), ISO_DATE_FORMAT, true);
  return parsed.isValid() ? parsed : null;
}

export function todayIso(): string {
  return dayjs().tz(DISPLAY_TIMEZONE).format(ISO_DATE_FORMAT);
}

export function daysAgoIso(days: number): string {
  return dayjs().tz(DISPLAY_TIMEZONE).subtract(days, "day").format(ISO_DATE_FORMAT);
}

export function ytdStartIso(): string {
  return dayjs().tz(DISPLAY_TIMEZONE).startOf("year").format(ISO_DATE_FORMAT);
}

export function subtractCalendarDays(isoDate: string, days: number): string {
  if (!isoDate || isoDate.length < 10) return "";
  const parsed = dayjs.utc(isoDate.slice(0, 10), ISO_DATE_FORMAT, true);
  if (!parsed.isValid()) return "";
  return parsed.subtract(days, "day").format(ISO_DATE_FORMAT);
}

export function subtractCalendarYears(
  isoDate: string | null | undefined,
  years: number
): string | undefined {
  const anchor = isoDate
    ? dayjs.utc(isoDate.slice(0, 10), ISO_DATE_FORMAT, true)
    : dayjs.utc();
  if (!anchor.isValid()) return undefined;
  return anchor.subtract(years, "year").format(ISO_DATE_FORMAT);
}

export function formatDateWithWeekday(iso: string): string {
  const parsed = parseIsoDate(iso);
  if (!parsed) return iso;
  return `${parsed.format(ISO_DATE_FORMAT)} ${WEEKDAY_CN[parsed.day()] ?? ""}`;
}

export function formatInTimeZone(
  input: string | number | null | undefined,
  tz: string = DISPLAY_TIMEZONE,
  fmt = "YYYY/MM/DD HH:mm"
): string {
  if (input === null || input === undefined || input === "") return "—";
  const d = typeof input === "number" ? dayjs.unix(input) : dayjs(input);
  if (!d.isValid()) return String(input);
  const effTz = tz || DISPLAY_TIMEZONE;
  try {
    return d.tz(effTz).format(fmt);
  } catch {
    return d.utc().format(fmt);
  }
}

export function toUnixSeconds(iso: string): number {
  const d = dayjs(iso);
  return d.isValid() ? d.unix() : 0;
}
