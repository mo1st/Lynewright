import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { attentionApi, type AttentionOverview } from "../api/attentionClient";
import { DATA_CHANGED } from "../lib/sharedRequest";

/** How often the counts are read while the page is on screen. */
export const REFRESH_MS = 30_000;
/** Coming back to the page reads them again, unless they are this fresh. */
const FRESH_MS = 5_000;
/** One action can be several requests; read once when they are done. */
const SETTLE_MS = 300;

type AttentionValue = { data: AttentionOverview | null; error: string; loading: boolean; refresh(): Promise<void> };
const EMPTY: AttentionValue = { data: null, error: "", loading: false, refresh: async () => undefined };
const AttentionContext = createContext(EMPTY);

/** What waits and what failed in every project. Refreshed on a timer, when the page is opened again and after every change. */
export function AttentionProvider({ children }: { children: ReactNode }) {
  const [data, setData] = useState<AttentionOverview | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const turn = useRef(0);
  const readAt = useRef(0);
  const refresh = useCallback(async () => {
    const mine = ++turn.current;
    readAt.current = Date.now();
    try {
      const next = await attentionApi.overview();
      if (mine === turn.current) { setData(next); setError(""); }
    } catch (caught) {
      // The last good answer stays on screen; the pages say that it could not be refreshed.
      if (mine === turn.current) setError(caught instanceof Error && caught.message ? caught.message : "The current state could not be loaded.");
    } finally { if (mine === turn.current) setLoading(false); }
  }, []);
  useEffect(() => {
    let settle = 0;
    const visible = () => { if (!document.hidden && Date.now() - readAt.current > FRESH_MS) void refresh(); };
    const changed = () => { window.clearTimeout(settle); settle = window.setTimeout(() => void refresh(), SETTLE_MS); };
    const workspace = () => { setData(null); setLoading(true); void refresh(); };
    void refresh();
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, REFRESH_MS);
    window.addEventListener("focus", visible);
    document.addEventListener("visibilitychange", visible);
    window.addEventListener(DATA_CHANGED, changed);
    window.addEventListener("lynewright:tenant-change", workspace);
    return () => {
      turn.current += 1;
      window.clearInterval(timer); window.clearTimeout(settle);
      window.removeEventListener("focus", visible);
      document.removeEventListener("visibilitychange", visible);
      window.removeEventListener(DATA_CHANGED, changed);
      window.removeEventListener("lynewright:tenant-change", workspace);
    };
  }, [refresh]);
  const value = useMemo(() => ({ data, error, loading, refresh }), [data, error, loading, refresh]);
  return <AttentionContext.Provider value={value}>{children}</AttentionContext.Provider>;
}

export function useAttention(): AttentionValue { return useContext(AttentionContext); }
