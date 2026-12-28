/** Assistants: their questions, where to ask them, their permissions, their keys, and disconnecting them. */
import { API_BASE_URL, ApiError, apiRequest, getSessionToken, type MCPOAuthConnection, type PlatformMcpClient } from "./client";

export type ApprovalState = "waiting" | "approved" | "in_use" | "used" | "refused" | "expired" | "cancelled";
export type Approval = {
  id: string; project_id: string; state: ApprovalState; assistant: string; question: string;
  asked_at: string | null; open_until: string | null; answered_at: string | null; usable_until: string | null;
  answered_by: string; reason: string; outcome: string; can_answer_here: boolean; why_not: string;
};

export type Channel = "auto" | "client" | "telegram" | "telegram_enforced";
export type ChannelChoice = { value: Channel; label: string; description: string };
export type Chosen = { channel: Channel | null };
export type ApprovalPreferences = {
  choices: ChannelChoice[];
  workspace: Chosen;
  projects: Array<Chosen & { id: string; name: string; telegram_ready: boolean }>;
  clients: Array<Chosen & { id: string; name: string; kind: string }>;
  times: Record<string, number>;
};

export type Permission = { id: string; label: string; level: string; read_only: boolean };
export type PermissionArea = { id: string; label: string; description: string; permissions: Permission[] };
export type PermissionPreset = { id: string; label: string; description: string; permissions: string[] };
export type PermissionGuide = { areas: PermissionArea[]; presets: PermissionPreset[] };

export type PermissionHistory = { action: string; changed_by: string; changed_at: number; added: string[]; removed: string[] };

const json = (method: string, body: unknown): RequestInit => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const connection = (id: string) => `/api/mcp-oauth/connections/${encodeURIComponent(id)}`;

export const assistantsApi = {
  approvals(state?: ApprovalState, limit = 100) {
    return apiRequest<Approval[]>(`/api/interactions/approvals?limit=${limit}${state ? `&state=${state}` : ""}`);
  },
  answer(id: string, decision: "approve" | "reject", note = "") {
    return apiRequest<Approval>(`/api/interactions/approvals/${encodeURIComponent(id)}/answer`, json("POST", { decision, note }));
  },
  preferences() { return apiRequest<ApprovalPreferences>("/api/interactions/approval-preferences"); },
  savePreference(scope: "workspace" | "project" | "client", scopeId: string, channel: Channel | null) {
    return apiRequest<ApprovalPreferences>("/api/interactions/approval-preferences", json("PUT", { scope, scope_id: scopeId, channel }));
  },
  permissionGuide() { return apiRequest<PermissionGuide>("/api/mcp-oauth/permissions"); },
  changePermissions(id: string, payload: { scopes: string[]; current_scopes: string[]; confirm_writes: boolean }) {
    return apiRequest<MCPOAuthConnection>(`${connection(id)}/permissions`, json("PUT", payload));
  },
  history(id: string) { return apiRequest<{ changes: PermissionHistory[] }>(`${connection(id)}/history`); },
  updateClient(id: string, payload: { expires_in_days: number }) {
    return apiRequest<PlatformMcpClient>(`/api/platform/mcp-clients/${encodeURIComponent(id)}`, json("PATCH", payload));
  },
  /** Ends the sessions and, if asked, this person's AI apps. Returns how many apps were disconnected. */
  async signOutEverywhere({ keepCurrent, disconnectApps }: { keepCurrent: boolean; disconnectApps: boolean }): Promise<number> {
    const params = new URLSearchParams();
    if (keepCurrent) params.set("keep_current", "true");
    if (disconnectApps) params.set("disconnect_apps", "true");
    // The count comes back in a header of an empty answer, which the shared request helper does not expose.
    const token = getSessionToken();
    const response = await fetch(`${API_BASE_URL}/api/auth/logout-all${params.size ? `?${params}` : ""}`, {
      method: "POST", headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null) as { detail?: unknown } | null;
      throw new ApiError(response.status, typeof body?.detail === "string" ? body.detail : "Could not sign out.");
    }
    return Number(response.headers.get("X-Apps-Disconnected") ?? 0);
  },
};
