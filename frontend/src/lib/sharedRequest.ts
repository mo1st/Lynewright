/** Sent after every successful change made from this dashboard, so counts are read again at once. */
export const DATA_CHANGED = "lynewright:data-changed";

type Entry = { promise: Promise<unknown>; settledAt: number };
const entries = new Map<string, Entry>();

/**
 * One request for everybody who asks for the same thing at the same time.
 * With `keepMs`, an answer that is not older than that is used again.
 */
export function shareRequest<T>(key: string, load: () => Promise<T>, keepMs = 0): Promise<T> {
  const known = entries.get(key);
  if (known && (known.settledAt === 0 || Date.now() - known.settledAt < keepMs)) return known.promise as Promise<T>;
  const promise = load();
  const entry: Entry = { promise, settledAt: 0 };
  entries.set(key, entry);
  promise.then(() => { entry.settledAt = Date.now(); }, () => { if (entries.get(key) === entry) entries.delete(key); });
  return promise;
}

/** Forget every answer and tell the pages: something was changed. */
export function announceChange(): void {
  entries.clear();
  if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent(DATA_CHANGED));
}
