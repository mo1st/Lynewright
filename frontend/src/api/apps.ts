// The apps of a project: GET|POST|PUT|DELETE /api/apps…, see docs/architecture/apps.md.
// All shapes of the server are here and nowhere else, so a change there is a change in this file.
import { apiRequest } from "./client";

export type AppState = "draft" | "waiting_for_approval" | "queued" | "building" | "built" | "starting" | "running" | "stopped" | "failed" | "unhealthy" | "waiting_to_restart";
export type AppChoice = { value: string; label: string };
/** Something the setup could not find out. `field` names the part of the plan it belongs to. */
export type AppQuestion = { id: string; field: string; text: string; choices: AppChoice[]; several?: boolean; optional?: boolean; suggested?: string; name?: string };
export type AppPlan = {
  language: string; mode: string; kind: "service" | "command" | "background"; argv: string[]; port: number; speaks: string;
  hosts: string[]; build_hosts: string[]; system_packages: string[]; environment: Record<string, string>; secrets: Array<{ name: string; credential_ref: string }>;
  data_path: string; limits: { cpu_millis: number; memory_mb: number; data_mb: number; build_minutes: number; [name: string]: number };
  [name: string]: unknown;
};
export type AppVersion = {
  id: string; number: number; state: string; in_use: boolean; plan: AppPlan | null; plan_sha256: string; source_sha256: string; source_bytes: number; source_commit: string;
  explain: string[]; questions: AppQuestion[]; warnings: string[]; problems: string[]; draft: Partial<AppPlan>;
  /** What each command starts, in full; `changed_commands` do something else than when the version was approved. */
  command_lines: string[]; commands_sha256: string; changed_commands: string[];
  /** The computer that a yes would choose now. Null while there is none, and for a version that needs no yes. */
  runs_on: { id: string; name: string } | null;
  can_approve: boolean; can_start: boolean; approved_by: string | null; approved_at: number | null; error_code: string; error: string; log_tail: string; created_at: number;
};
export type AppSummary = {
  id: string; slug: string; name: string; about: string; source: { kind: "github" | "starter" | "files"; ref: string };
  state: AppState; state_text: string; desired: "running" | "stopped"; kind: string; language: string;
  current_version: { id: string; number: number } | null; next_version: { id: string; number: number; state: string } | null;
  helper: { id: string; name: string; connected: boolean } | null; open_mode: "private" | "public" | "closed"; can_open: boolean;
  integration_id: string | null; connection_outdated: boolean; memory_mb: number | null; cpu_percent: number | null; restarts: number; created_at: number; updated_at: number;
};
export type AppEvent = { kind: string; detail: Record<string, unknown>; at: number };
export type AppDetail = AppSummary & { versions: AppVersion[]; events: AppEvent[] };
export type AppList = { enabled: boolean; apps: AppSummary[]; limits: { apps: number; memory_mb: number } };
export type AppHelper = { helper_id: string; name: string; ready: boolean; connected: boolean; problems: string[]; seen_at: number | null; apps: number; running_apps: number; max_apps: number; memory_mb: number; memory_used_mb: number; disk_free_mb: number; opens_apps: boolean };
export type AppHelpers = { enabled: boolean; ready: boolean; helpers: AppHelper[]; message: string };
export type AppSource = { kind: "github"; url: string; ref?: string } | { kind: "starter"; id: string; answers?: Record<string, unknown> } | { kind: "files"; files: Record<string, string> };
export type AppFiles = { version_id: string; source_sha256: string; list: Array<{ path: string; bytes?: number }>; files: Record<string, string>; left_out: string[] };
export type AppConnection = { integration_id: string; operations: Array<{ id: string; description: string; approved: boolean }>; left_out?: unknown[]; next?: string };

const BASE = "/api/apps";
const at = (projectId: string, path = "", values: Record<string, string> = {}) => `${BASE}${path}?${new URLSearchParams({ project_id: projectId, ...values })}`;
const one = (appId: string, path = "") => `/${encodeURIComponent(appId)}${path}`;
const send = (method: string, body?: unknown): RequestInit => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });

export const appsApi = {
  list: (projectId: string) => apiRequest<AppList>(at(projectId)),
  get: (projectId: string, appId: string) => apiRequest<AppDetail>(at(projectId, one(appId))),
  create: (projectId: string, body: { name: string; about?: string; source: AppSource }) => apiRequest<AppDetail>(at(projectId), send("POST", body)),
  update: (projectId: string, appId: string, body: { name?: string; about?: string; open_mode?: AppSummary["open_mode"] }) => apiRequest<AppDetail>(at(projectId, one(appId, "/settings")), send("PUT", body)),
  changePlan: (projectId: string, appId: string, body: { changes?: Record<string, unknown>; answers?: Record<string, unknown> }) => apiRequest<AppDetail>(at(projectId, one(appId, "/plan")), send("PUT", body)),
  approve: (projectId: string, appId: string, version: Pick<AppVersion, "id" | "plan_sha256" | "source_sha256" | "commands_sha256" | "runs_on">) => apiRequest<AppDetail>(at(projectId, one(appId, "/approve")), send("POST", { version_id: version.id, plan_sha256: version.plan_sha256, source_sha256: version.source_sha256, commands_sha256: version.commands_sha256, helper_id: version.runs_on?.id ?? "" })),
  act: (projectId: string, appId: string, action: "start" | "stop" | "restart") => apiRequest<AppDetail>(at(projectId, one(appId, `/${action}`)), send("POST")),
  rollback: (projectId: string, appId: string, versionId: string) => apiRequest<AppDetail>(at(projectId, one(appId, "/rollback")), send("POST", { version_id: versionId })),
  remove: (projectId: string, appId: string, removeData: boolean) => apiRequest<{ deleted: boolean; waiting_for_helper: boolean }>(at(projectId, one(appId)), send("DELETE", { remove_data: removeData })),
  logs: (projectId: string, appId: string, lines = 200) => apiRequest<{ fresh: boolean; text: string; note: string }>(at(projectId, one(appId, "/logs"), { lines: String(lines) })),
  open: (projectId: string, appId: string) => apiRequest<{ url: string }>(at(projectId, one(appId, "/open")), send("POST")),
  connect: (projectId: string, appId: string) => apiRequest<AppConnection>(at(projectId, one(appId, "/connect")), send("POST")),
  files: (projectId: string, appId: string) => apiRequest<AppFiles>(at(projectId, one(appId, "/files"))),
  /** A file with null as its text is removed. */
  writeFiles: (projectId: string, appId: string, files: Record<string, string | null>) => apiRequest<AppDetail>(at(projectId, one(appId, "/files")), send("PUT", { files })),
  helpers: (projectId: string) => apiRequest<AppHelpers>(at(projectId, "/helpers")),
  /** A computer runs the apps of one project, or of every project in the workspace. */
  addHelper: (projectId: string, name: string, allProjects = false) => apiRequest<{ name: string; command: string; expires_at: number }>(at(projectId, "/helpers"), send("POST", { name, all_projects: allProjects })),
  removeHelper: (projectId: string, helperId: string) => apiRequest<{ removed: boolean }>(at(projectId, `/helpers/${encodeURIComponent(helperId)}`), { method: "DELETE" }),
};

/** The words of a command, with quotes kept together: python main.py "my file". */
export const commandWords = (line: string) => [...line.matchAll(/"([^"]*)"|'([^']*)'|(\S+)/g)].map((match) => match[1] ?? match[2] ?? match[3]);

/** Answers that make the server look again. Everything else is a part of the plan that a person sets. */
const LOOKS_AGAIN = new Set(["root", "language", "start", "kind", "port", "version", "functions"]);
export type AppAnswers = Record<string, string | string[]>;
export function answersFor(version: Pick<AppVersion, "questions">, values: AppAnswers): Record<string, unknown> {
  const given = version.questions.filter((question) => LOOKS_AGAIN.has(question.id) && values[question.id]?.length);
  return Object.fromEntries(given.map(({ id }) => [id, id === "start" || id === "port" ? Number(values[id]) : values[id]]));
}
export function changesFor(version: Pick<AppVersion, "plan" | "draft" | "questions">, values: AppAnswers): Record<string, unknown> {
  const plan = version.plan ?? version.draft ?? {};
  const changes: Record<string, unknown> = {};
  for (const question of version.questions) {
    const value = values[question.id];
    if (LOOKS_AGAIN.has(question.id) || !value?.length) continue;
    if (question.field === "argv") changes.argv = commandWords(String(value));
    else if (question.field === "secrets" && question.name) changes.secrets = [...(changes.secrets as AppPlan["secrets"] ?? plan.secrets ?? []).filter((item) => item.name !== question.name), { name: question.name, credential_ref: String(value) }];
    else if (question.field === "environment" && question.name) changes.environment = { ...(changes.environment as Record<string, string> ?? plan.environment ?? {}), [question.name]: String(value) };
    else if (question.field === "hosts" || question.field === "build_hosts") changes[question.field] = [...new Set([...(plan[question.field] ?? []), ...(Array.isArray(value) ? value : [value])])];
    else changes[question.field] = value;
  }
  return changes;
}

/** The version that a person has to look at next: the newest one, while nothing was decided about it. */
export const waitingVersion = (app: AppDetail) => { const newest = app.versions[0]; return newest && ["draft", "waiting_for_approval"].includes(newest.state) ? newest : null; };
const MOVING = new Set(["queued", "building", "built", "starting", "waiting_to_restart"]);
export const isMoving = (app: AppSummary) => MOVING.has(app.state) || Boolean(app.next_version && MOVING.has(app.next_version.state));
