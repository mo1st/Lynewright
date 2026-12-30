import type {
  AiModelOption, AiProviderProfile, AiProviderProfilePayload, AiProviderTestResponse,
  AiSettingsPayload, AiSettingsRead, AIProviderTaskSettings, AITaskReadiness,
  ApplicationLogList,
} from "../types";
import { announceChange } from "../lib/sharedRequest";

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "";
const SESSION_KEY = "lynewright.session-token";
const TENANT_KEY = "lynewright.active-tenant";
const PROJECT_KEY = "lynewright.active-project";

export type CurrentUserTenant = { id: string; slug: string; name: string; role: string; default_project_id?: string | null; preferred_project_id?: string | null };
export type CurrentUser = { id: number; email: string; role: string; is_active: boolean; synthetic?: boolean; active_tenant_id?: string | null; tenants: CurrentUserTenant[] };
export type ManagedUser = { id: number; email: string; role: string; is_active: boolean; created_at: string; updated_at: string };
export type CredentialMetadata = { name: string; kind: string | null; configured: boolean; created_at: string | null; updated_at: string | null };
export type CredentialReference = { consumer: string; label: string };
/** Whether the people of a workspace may name a credential themselves. */
export type CredentialWorkspace = { id: string; name: string; allowed: boolean };
export type ResourceLimitField = { key: string; lane: "runtime" | "build"; label: string; description: string; unit: "bytes" | "millicpu" | "count" | "seconds"; minimum: number };
export type ResourceLimitValue = { key: string; available: boolean; configured: number | null; default?: number; ceiling?: number; effective?: number };
export type ResourceLimitWorker = { worker_id: string; tenant_id: string; name: string; enabled: boolean; host: { memory_bytes: number; reserved_memory_bytes: number; cpu_millis: number } | null; runtime_usage: { runtimes: number | null; reserved_memory_bytes: number | null } | null; limits: ResourceLimitValue[]; updated_at: number | null; updated_by: string | null; warnings?: string[] };
export type RuntimeLimit = { key: string; label: string; description: string; unit: "seconds" | "minutes" | "bytes"; minimum: number; maximum: number; default: number; configured: number | null; effective: number; enforced_in: string };
export type FixedLimit = { key: string; label: string; value: number; unit: string; enforced_in: string; reason: string };
export type RuntimeLimitsOverview = { limits: RuntimeLimit[]; read_only: FixedLimit[]; updated_at: number | null; updated_by: string | null };
export type ResourceLimitsOverview = { workers: ResourceLimitWorker[]; fields: ResourceLimitField[] };
export type ManagedMedia = { id: string; name: string; content_type: string; project_id: string; created_at: string; bytes: number; integration_id: string };
export type ManagedUploadPolicy = { max_upload_bytes: number; allowed_content_types: string[] };
export type ManagedUploadSession = ManagedUploadPolicy & { id: string; name: string; state: string; size: number; received: number; content_type: string; media_id?: string | null; sha256?: string | null; created_at: number; expires_at: number; transport?: "https" };
export type ManagedUploadStart = ManagedUploadSession & { put_path: string; expires_in_seconds: number };
export type ManagedUploadGrant = { put_path: string; expires_in_seconds: number };
export type PlatformMcpClient = { id: string; name: string; type: string; audience?: "mcp" | "api"; permission_mode: string; granted_capabilities: string[]; enabled: boolean; created_at: string; updated_at: string; last_authenticated_at: string | null; tenant_id: string; project_ids: string[]; on_behalf_of: string; expires_at?: string | null; expired?: boolean };
export type AutomationPlan = {
  id: string; project_id: string; status: string; revision: number; plan_hash: string; expires_at_epoch: number;
  objective: string; constraints: Record<string, unknown>;
  line_preview: { id: string; name: string; enabled: boolean; persisted: boolean; definition: Record<string, unknown> };
  operation_snapshots: Array<{ operation_id: string; revision: string; contract: string; operation: string; capability: string; risk_class: string }>;
  authorization: { approved: boolean; approved_by: string; approved_at: string; expires_at_epoch: number | null };
};
export type IntegrationDeployment = {
  id: string; project_id: string; integration_id: string; integration_name: string;
  worker_id: string; state: string; intent_hash: string; expires_at: number;
  approved_by: string | null; error_code: string | null; runtime_ready: boolean;
  intent: { image: string; kind: string; cpu_millis: number; memory_bytes: number; pids: number; wheel_sha256?: string | null };
};
export type MCPOAuthRequestInfo = { request_id: string; application_name: string; redirect_origin: string; requested_scopes: string[]; default_scopes: string[]; account_email: string; expires_at: number; replaceable_connections?: MCPOAuthReplaceable[] };
export type MCPOAuthReplaceable = { id: string; application_name: string; redirect_origins: string[]; created_at: string; status: string; last_used_at: number | null; approved_scopes: string[]; preselected_scopes: string[] };
export type MCPOAuthDecision = { approved: boolean; scopes: string[]; confirm_writes: boolean; replaces_connection_id?: string };
export type MCPOAuthDecisionResult = { redirect_to: string };
export type MCPOAuthConnection = { id: string; application_name: string; account_email: string; approved_scopes: string[]; created_at: string; revoked_at: string | null; can_add_permissions?: boolean; status?: "signed_in" | "signed_out" | "revoked" | "replaced"; last_used_at?: number | null; signed_in_until?: number | null; reconnect_by?: number | null; reconnect_soon?: boolean };
export type SocialOAuthGroup = "meta" | "youtube";
export type SocialProvider = "facebook" | "instagram" | "youtube";
export type SocialOAuthStatus = { enabled: boolean; redirect_uris: Record<SocialOAuthGroup, string> };
export type SocialAppSettings = { configured: boolean; client_id_hint: string | null; updated_at: number | null; config_id?: string | null };
export type SocialAccount = { brand_id: string; locale: string; provider: SocialProvider; remote_account_id: string; status: string; token_expiry: number | null; last_verified_at: number | null; publisher_mode?: SocialPublisherMode };
export type SocialPublisherMode = "buffer" | "direct" | "disabled";
export type SocialPending = { candidates: Array<{ remote_account_id: string; name: string }> };
export type AiModelsResult = { ok: boolean; models: AiModelOption[]; error?: string };
export type AIProviderSettingsResponse = { providers: AIProviderTaskSettings[] };
export type AIReadinessResponse = { tasks: AITaskReadiness[] };

export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(status: number, message: string, detail?: unknown) { super(message); this.name = "ApiError"; this.status = status; this.detail = detail; }
}
export function describeApiError(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

let activeTenantId = "";
let activeProjectId = "";
export function getSessionToken(): string { try { return window.localStorage.getItem(SESSION_KEY) ?? ""; } catch { return ""; } }
export function setSessionToken(token: string): void { try { if (token) window.localStorage.setItem(SESSION_KEY, token); else window.localStorage.removeItem(SESSION_KEY); } catch { /* private browsing keeps the in-memory session */ } }
export function getActiveTenantId(): string { return activeTenantId || (() => { try { return window.localStorage.getItem(TENANT_KEY) ?? ""; } catch { return ""; } })(); }
export function setActiveTenantId(value: string): void { activeTenantId = value.trim(); try { if (activeTenantId) window.localStorage.setItem(TENANT_KEY, activeTenantId); else window.localStorage.removeItem(TENANT_KEY); } catch { /* in-memory fallback */ } }
export function getActiveProjectId(): string { return activeProjectId || (() => { try { return window.localStorage.getItem(PROJECT_KEY) ?? ""; } catch { return ""; } })(); }
export function setActiveProjectId(value: string): void { activeProjectId = value.trim(); try { if (activeProjectId) window.localStorage.setItem(PROJECT_KEY, activeProjectId); else window.localStorage.removeItem(PROJECT_KEY); } catch { /* in-memory fallback */ } }

function requestHeaders(input?: HeadersInit): Headers {
  const headers = new Headers(input);
  const token = getSessionToken();
  if (token && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${token}`);
  const tenant = getActiveTenantId();
  const project = getActiveProjectId();
  if (tenant && !headers.has("X-Lynewright-Tenant-ID")) headers.set("X-Lynewright-Tenant-ID", tenant);
  if (project && !headers.has("X-Lynewright-Project-ID")) headers.set("X-Lynewright-Project-ID", project);
  return headers;
}

export async function apiRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, { ...init, headers: requestHeaders(init.headers) });
  if (response.ok && !["GET", "HEAD"].includes((init.method ?? "GET").toUpperCase())) announceChange();
  if (response.status === 204) return undefined as T;
  const contentType = response.headers.get("content-type") ?? "";
  const payload = contentType.includes("json") ? await response.json().catch(() => null) : await response.text().catch(() => "");
  if (!response.ok) {
    const detail = payload && typeof payload === "object" ? (payload as Record<string, unknown>).detail : payload;
    const message = typeof detail === "string" ? detail : response.statusText || `Request failed (${response.status})`;
    throw new ApiError(response.status, message, detail);
  }
  return payload as T;
}

function query(path: string, values: Record<string, string | number | undefined>): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value !== undefined && value !== "") params.set(key, String(value));
  return params.size ? `${path}?${params.toString()}` : path;
}

export const api = {
  async login(email: string, password: string): Promise<CurrentUser> {
    const result = await apiRequest<{ token: string }>("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password }) });
    setSessionToken(result.token);
    const current = await api.me();
    setActiveTenantId(current.active_tenant_id ?? current.tenants[0]?.id ?? "");
    return current;
  },
  async logout(): Promise<void> { try { await apiRequest("/api/auth/logout", { method: "POST" }); } finally { setSessionToken(""); } },
  me() { return apiRequest<CurrentUser>("/api/auth/me"); },
  listUsers() { return apiRequest<ManagedUser[]>("/api/auth/users"); },
  createUser(payload: { email: string; password: string; role: string }) { return apiRequest<ManagedUser>("/api/auth/users", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  updateUser(id: number, payload: { email?: string; role?: string; is_active?: boolean; password?: string }) { return apiRequest<ManagedUser>(`/api/auth/users/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  deleteUser(id: number) { return apiRequest<{ id: number; email: string; deleted: boolean }>(`/api/auth/users/${id}`, { method: "DELETE" }); },
  changeMyPassword(payload: { current_password: string; new_password: string; disconnect_apps?: boolean }) { return apiRequest<{ changed: boolean; apps_disconnected?: number }>("/api/auth/me/password", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  changeMyEmail(payload: { new_email: string; current_password: string }) { return apiRequest<{ email: string }>("/api/auth/me/email", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  logoutAll(keepCurrent = false) { return apiRequest<void>(`/api/auth/logout-all${keepCurrent ? "?keep_current=true" : ""}`, { method: "POST" }); },
  tenants() { return apiRequest<CurrentUserTenant[]>("/api/tenants"); },
  listTenantProjects(tenantId: string) { return apiRequest<Array<{ project_id: string; tenant_id: string; name?: string }>>(`/api/tenants/${encodeURIComponent(tenantId)}/projects`); },
  getCredentials() { return apiRequest<CredentialMetadata[]>("/api/settings/credentials"); },
  getCredentialReferences(name: string) { return apiRequest<CredentialReference[]>(`/api/settings/credentials/${encodeURIComponent(name)}/references`); },
  getCredentialWorkspaces(name: string) { return apiRequest<CredentialWorkspace[]>(`/api/settings/credentials/${encodeURIComponent(name)}/workspaces`); },
  saveCredentialWorkspaces(name: string, tenantIds: string[]) { return apiRequest<CredentialWorkspace[]>(`/api/settings/credentials/${encodeURIComponent(name)}/workspaces`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tenant_ids: tenantIds }) }); },
  saveCredential(payload: { name: string; kind?: string; secret: string }) { return apiRequest<CredentialMetadata>("/api/settings/credentials", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  deleteCredential(name: string) { return apiRequest<{ name: string; deleted: boolean }>(`/api/settings/credentials/${encodeURIComponent(name)}`, { method: "DELETE", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ confirm_name: name }) }); },
  getRuntimeLimits() { return apiRequest<RuntimeLimitsOverview>("/api/settings/runtime-limits"); },
  saveRuntimeLimits(limits: Record<string, number | null>) { return apiRequest<RuntimeLimitsOverview>("/api/settings/runtime-limits", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limits }) }); },
  getResourceLimits() { return apiRequest<ResourceLimitsOverview>("/api/settings/resource-limits"); },
  saveResourceLimits(workerId: string, limits: Record<string, number | null>) { return apiRequest<ResourceLimitWorker>(`/api/settings/resource-limits/${encodeURIComponent(workerId)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limits }) }); },
  listManagedMedia() { return apiRequest<{ items: ManagedMedia[] }>("/api/media"); },
  beginMediaUpload(projectId: string, payload: { name: string; size: number; content_type: string; idempotency_key: string }) { return apiRequest<ManagedUploadStart>(`/api/projects/${encodeURIComponent(projectId)}/media/uploads`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  grantMediaUpload(projectId: string, uploadId: string) { return apiRequest<ManagedUploadGrant>(`/api/projects/${encodeURIComponent(projectId)}/media/uploads/${encodeURIComponent(uploadId)}/grant`, { method: "POST" }); },
  mediaUploadStatus(projectId: string, uploadId: string) { return apiRequest<ManagedUploadSession>(`/api/projects/${encodeURIComponent(projectId)}/media/uploads/${encodeURIComponent(uploadId)}`); },
  mediaUploadPolicy() { return apiRequest<ManagedUploadPolicy>("/api/media/uploads/policy"); },
  listPlatformMcpClients() { return apiRequest<{ clients: PlatformMcpClient[]; mcp_url: string }>("/api/platform/mcp-clients"); },
  createPlatformMcpClient(payload: { name: string; client_type: "mcp"; audience?: "mcp" | "api"; permission_mode: "custom"; granted_capabilities: string[]; expires_in_days?: number }) { return apiRequest<PlatformMcpClient & { access_token: string }>("/api/platform/mcp-clients", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  deletePlatformMcpClient(id: string) { return apiRequest<void>(`/api/platform/mcp-clients/${encodeURIComponent(id)}`, { method: "DELETE" }); },
  listAutomationPlans(projectId: string) { return apiRequest<{ items: AutomationPlan[] }>(`/api/automation/plans?project_id=${encodeURIComponent(projectId)}`); },
  listIntegrationDeployments(projectId: string) { return apiRequest<{ enabled: boolean; requests: IntegrationDeployment[] }>(`/api/deployments/requests?project_id=${encodeURIComponent(projectId)}`); },
  approveIntegrationDeployment(id: string, intentHash: string) { return apiRequest<IntegrationDeployment>(`/api/deployments/requests/${encodeURIComponent(id)}/approve`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ intent_hash: intentHash }) }); },
  authorizeAutomationPlan(id: string, payload: { project_id: string; revision: number; plan_hash: string }) { return apiRequest<AutomationPlan>(`/api/automation/plans/${encodeURIComponent(id)}/authorize`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  deleteManagedMedia(id: string) { return apiRequest<{ id: string; deleted: boolean }>(`/api/media/${encodeURIComponent(id)}`, { method: "DELETE", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ confirm_media_id: id }) }); },
  getApplicationLogs(params: { level?: string; category?: string; search?: string } = {}) {
    return apiRequest<ApplicationLogList>(query("/api/logs", { ...params, project_id: getActiveProjectId(), limit: 100 }));
  },
  clearApplicationLogs() { return apiRequest<void>(query("/api/logs", { project_id: getActiveProjectId() }), { method: "DELETE" }); },
  reportFrontendLog(payload: { level: string; category: string; message: string; details?: Record<string, unknown>; request_path?: string; correlation_id?: string }) {
    if (!getActiveTenantId()) return Promise.resolve(undefined);
    return apiRequest<{ accepted: boolean }>("/api/logs/frontend", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  },
  getAiSettings() { return apiRequest<AiSettingsRead>("/api/settings/ai"); },
  saveAiSettings(payload: AiSettingsPayload) { return apiRequest<AiSettingsRead>("/api/settings/ai", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  testAiSettings(payload: AiSettingsPayload) { return apiRequest<AiProviderTestResponse>("/api/settings/ai/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  createAiProviderProfile(payload: AiProviderProfilePayload) { return apiRequest<AiProviderProfile>("/api/settings/ai/providers", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  updateAiProviderProfile(id: number, payload: AiProviderProfilePayload) { return apiRequest<AiProviderProfile>(`/api/settings/ai/providers/${id}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  deleteAiProviderProfile(id: number) { return apiRequest<void>(`/api/settings/ai/providers/${id}`, { method: "DELETE" }); },
  testAiProviderProfile(id: number) { return apiRequest<AiProviderTestResponse>(`/api/settings/ai/providers/${id}/test`, { method: "POST" }); },
  getAiModels(payload: AiSettingsPayload) { return apiRequest<AiModelsResult>("/api/settings/ai/models", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  getAiProviderProfileModels(id: number) { return apiRequest<AiModelsResult>(`/api/settings/ai/providers/${id}/models`, { method: "POST" }); },
  getSocialOAuthStatus() { return apiRequest<SocialOAuthStatus>("/api/social/oauth/status"); },
  getSocialApp(group: SocialOAuthGroup) { return apiRequest<SocialAppSettings>(`/api/social/apps/${group}`); },
  saveSocialApp(group: SocialOAuthGroup, payload: { client_id?: string; client_secret?: string; config_id?: string }) { return apiRequest<SocialAppSettings>(`/api/social/apps/${group}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  listSocialAccounts() { return apiRequest<{ accounts: SocialAccount[] }>("/api/social/accounts"); },
  startSocialOAuth(group: SocialOAuthGroup, payload: { provider: SocialProvider; brand_id: string; locale: string; remote_account_id?: string }) { return apiRequest<{ authorize_url: string }>(`/api/social/oauth/${group}/start`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  getSocialPending(id: string) { return apiRequest<SocialPending>(`/api/social/oauth/pending/${encodeURIComponent(id)}`); },
  selectSocialPending(id: string, remoteAccountId: string) { return apiRequest<{ status: string; provider: SocialProvider }>(`/api/social/oauth/pending/${encodeURIComponent(id)}/select`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ remote_account_id: remoteAccountId }) }); },
  setSocialAccountMode(accountKey: string, mode: SocialPublisherMode) { return apiRequest<{ account_key: string; publisher_mode: SocialPublisherMode }>(`/api/social/accounts/${encodeURIComponent(accountKey)}/mode`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode }) }); },
  forgetSocialAccount(accountKey: string) { return apiRequest<{ account_key: string; status: string }>(`/api/social/accounts/${encodeURIComponent(accountKey)}/record`, { method: "DELETE" }); },
  disconnectSocialAccount(accountKey: string) { return apiRequest<{ account_key: string; status: string }>(`/api/social/accounts/${encodeURIComponent(accountKey)}`, { method: "DELETE" }); },
  getAIProviderSettings() { return apiRequest<AIProviderSettingsResponse>("/api/ai/providers"); },
  updateAIProviderSettings(taskType: string, payload: Record<string, unknown>) { return apiRequest<AIProviderTaskSettings>(`/api/ai/providers/${encodeURIComponent(taskType)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); },
  getAIReadiness() { return apiRequest<AIReadinessResponse>("/api/ai/readiness"); },
  getMcpOAuthRequest(id: string) { return apiRequest<MCPOAuthRequestInfo>(`/api/mcp-oauth/requests/${encodeURIComponent(id)}`); },
  listMcpOAuthConnections() { return apiRequest<{ connections: MCPOAuthConnection[] }>("/api/mcp-oauth/connections"); },
  revokeMcpOAuthConnection(id: string) { return apiRequest<MCPOAuthConnection>(`/api/mcp-oauth/connections/${encodeURIComponent(id)}/revoke`, { method: "POST" }); },
  decideMcpOAuthRequest(id: string, decision: MCPOAuthDecision) { return apiRequest<MCPOAuthDecisionResult>(`/api/mcp-oauth/requests/${encodeURIComponent(id)}/decision`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(decision) }); },
};
