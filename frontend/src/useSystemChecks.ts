import { useCallback, useEffect, useState } from "react";
import { integrationManagementApi } from "./api/integrationManagementClient";
import type { IntegrationManagementSummary } from "./types";

/** This check asks every runner and takes seconds, so it is read rarely and never holds up the rest of the page. */
export const SYSTEM_CHECK_MS = 5 * 60_000;

export type SystemChecks = { items: IntegrationManagementSummary[]; loading: boolean; error: string };

export function useSystemChecks(): SystemChecks {
  const [state, setState] = useState<SystemChecks>({ items: [], loading: true, error: "" });
  const load = useCallback(async (active: () => boolean) => {
    try {
      const { items } = await integrationManagementApi.list(SYSTEM_CHECK_MS);
      if (active()) setState({ items, loading: false, error: "" });
    } catch (caught) {
      if (active()) setState((current) => ({ ...current, loading: false, error: caught instanceof Error && caught.message ? caught.message : "Integration status is unavailable." }));
    }
  }, []);
  useEffect(() => {
    let mounted = true;
    const active = () => mounted;
    void load(active);
    const timer = window.setInterval(() => { if (!document.hidden) void load(active); }, SYSTEM_CHECK_MS);
    return () => { mounted = false; window.clearInterval(timer); };
  }, [load]);
  return state;
}
