/** Dates for assistant connections and keys. Stored times are UTC, with or without a zone written. */
export function epochOf(value?: string | null): number | null {
  if (!value) return null;
  const text = value.includes("T") ? value : `${value.replace(" ", "T")}Z`;
  const time = new Date(text).getTime();
  return Number.isFinite(time) ? time / 1000 : null;
}

export function dayText(seconds?: number | null): string {
  return typeof seconds === "number" ? new Date(seconds * 1000).toLocaleDateString(undefined, { dateStyle: "medium" }) : "";
}

const DAY = 86_400_000;
const startOf = (date: Date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();

/** The value of a date field for the reader's own calendar. */
export function dateValue(date: Date): string {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

/** Whole days from today to the chosen date; the server counts a key's end date in days from now. */
export function daysUntil(value: string, now = new Date()): number {
  const [year, month, day] = value.split("-").map(Number);
  return Math.round((startOf(new Date(year, month - 1, day)) - startOf(now)) / DAY);
}
