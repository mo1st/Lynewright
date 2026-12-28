import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { healthApi, type HealthState } from "../api/healthClient";
import { useAttention } from "./AttentionContext";

type HealthValue = { data: HealthState | null; error: string; refresh(): Promise<void> };
const EMPTY: HealthValue = { data: null, error: "", refresh: async () => undefined };
const HealthContext = createContext(EMPTY);

/** Whether Lynewright itself works. Read again whenever the attention data is, so both show the same moment. */
export function HealthProvider({ children }: { children: ReactNode }) {
  const attention = useAttention();
  const [data, setData] = useState<HealthState | null>(null);
  const [error, setError] = useState("");
  const turn = useRef(0);
  const refresh = useCallback(async () => {
    const mine = ++turn.current;
    try {
      const next = await healthApi.status();
      if (!Array.isArray(next?.needs_you)) throw new Error("The server did not give an answer that can be read.");
      if (mine === turn.current) { setData(next); setError(""); }
    } catch (caught) {
      if (mine === turn.current) setError(caught instanceof Error && caught.message ? caught.message : "The server did not answer.");
    }
  }, []);
  useEffect(() => { void refresh(); }, [refresh, attention.data, attention.error]);
  useEffect(() => {
    const workspace = () => { turn.current += 1; setData(null); setError(""); };
    window.addEventListener("lynewright:tenant-change", workspace);
    return () => window.removeEventListener("lynewright:tenant-change", workspace);
  }, []);
  const value = useMemo(() => ({ data, error, refresh }), [data, error, refresh]);
  return <HealthContext.Provider value={value}>{children}</HealthContext.Provider>;
}

export function useHealth(): HealthValue { return useContext(HealthContext); }
