/** Times as a person reads them. Every value is in seconds since 1970. */
export function absoluteTime(seconds?: number | null): string {
  return typeof seconds === "number" ? new Date(seconds * 1000).toLocaleString() : "Not started";
}

const UNITS: Array<[Intl.RelativeTimeFormatUnit, number, number]> = [
  ["second", 60, 1], ["minute", 3600, 60], ["hour", 86400, 3600], ["day", 604800, 86400], ["week", 2592000, 604800], ["month", Infinity, 2592000],
];

export function relativeTime(seconds?: number | null): string {
  if (typeof seconds !== "number") return "Not started";
  const delta = seconds - Date.now() / 1000;
  const [unit, , divisor] = UNITS.find(([, limit]) => Math.abs(delta) < limit) ?? UNITS[UNITS.length - 1];
  return new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(Math.round(delta / divisor), unit);
}

export function duration(seconds?: number | null): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "—";
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total}s`;
  if (total < 3600) return `${Math.floor(total / 60)}m ${total % 60}s`;
  return `${Math.floor(total / 3600)}h ${Math.floor((total % 3600) / 60)}m`;
}

/** When the reader's day began, so "today" means their day and not the server's. */
export function startOfToday(): number {
  const day = new Date();
  day.setHours(0, 0, 0, 0);
  return day.getTime() / 1000;
}
