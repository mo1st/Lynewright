import { apiRequest } from "./client";

export type HealthStatus = "ok" | "warning" | "bad" | "unknown" | "info";
export type HealthItem = { check_id: string; target: string; name: string; status: HealthStatus; summary: string; meaning: string; action: string; since: string | null; muted: boolean };
export type HealthCheckState = { check_id: string; title: string; status: HealthStatus; summary: string; checked_at: string | null; alerts: boolean; muted: boolean; items?: HealthItem[] };
export type HealthState = { ok: boolean; watching: boolean; summary: string; checked_at: string | null; needs_you: HealthItem[]; muted: HealthItem[]; notes: HealthItem[]; checks: HealthCheckState[] };

export type HealthNumber = { key: string; label: string; description: string; unit: string; minimum: number; maximum: number; default: number; value: number };
export type HealthSettings = {
  enabled: boolean; quiet_from: string; quiet_to: string; timezone: string; project_id: string;
  muted: Array<{ check_id: string; target: string; until: number | null }>;
  numbers: HealthNumber[];
  checks: Array<{ check_id: string; title: string; alerts: boolean; thresholds: HealthNumber[] }>;
};

/** How long a mute lasts; `null` is until somebody turns it on again. */
export const MUTE_CHOICES: Array<{ hours: number | null; label: string }> = [
  { hours: 24, label: "For 1 day" }, { hours: 168, label: "For 1 week" }, { hours: null, label: "Until turned on again" },
];

const json = (method: string, body: unknown): RequestInit => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const healthApi = {
  status() { return apiRequest<HealthState>("/api/health-watch?verbose=true"); },
  settings() { return apiRequest<HealthSettings>("/api/health-watch/settings"); },
  saveSettings(changes: Record<string, unknown>) { return apiRequest<HealthSettings>("/api/health-watch/settings", json("PUT", changes)); },
  mute(checkId: string, target: string, hours: number | null) { return apiRequest("/api/health-watch/mute", json("POST", { check_id: checkId, target, ...(hours === null ? {} : { hours }) })); },
  /** A problem can be muted on its own or with its whole check; turning it on again clears both. */
  async unmute(checkId: string, target: string) {
    await apiRequest("/api/health-watch/unmute", json("POST", { check_id: checkId, target }));
    if (target) await apiRequest("/api/health-watch/unmute", json("POST", { check_id: checkId, target: "" }));
  },
};

export const epoch = (iso: string | null | undefined): number | null => {
  const value = iso ? Date.parse(iso) : NaN;
  return Number.isNaN(value) ? null : value / 1000;
};
