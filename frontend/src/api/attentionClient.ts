import { apiRequest, getActiveTenantId } from "./client";
import type { HoldState } from "./productionLinesClient";
import { shareRequest } from "../lib/sharedRequest";
import { startOfToday } from "../lib/time";

export type StartedBy = { kind: "automation" | "person" | "assistant" | "system"; name: string };

/** `kind`: what is asked. `input` is a run that waits for another system, not for a person. */
export type WaitingItem = {
  id: string;
  kind: "review" | "choice" | "operator" | "assistant" | "input";
  answer_in: "dashboard" | "telegram" | "run";
  run_id: string;
  stage_id: string;
  line_id: string;
  line_name: string;
  version_label: string;
  project_id: string;
  project_name: string;
  title: string;
  about: string;
  since: number | null;
  sent_at: number | null;
  expires_at: number | null;
  chat_state: "" | "sent" | "sending" | "not_sent" | "no_chat";
  can_remind: boolean;
  chat_url?: string;
};

export type FailedItem = {
  run_id: string;
  status: "failed" | "done_with_errors";
  line_id: string;
  line_name: string;
  version_label: string;
  project_id: string;
  project_name: string;
  failed_at: number;
  step: string;
  about: string;
  reason: string;
  next_step: string;
  published: string;
  expired: boolean;
  running_again: boolean;
};

export type HeldItem = {
  kind: "line" | "run";
  run_id: string;
  line_id: string;
  line_name: string;
  version_label: string;
  project_id: string;
  project_name: string;
  held_at: number | null;
  held_by: string;
  reason: string;
  automatic: boolean;
};

export type ProjectActivity = {
  project_id: string; name: string; lines: number; runs_today: number; running: number; waiting: number; failed: number; held: number;
  last_activity_at: number | null;
};

export type RunRow = HoldState & {
  id: string;
  line_id: string;
  line_name: string;
  version_label: string;
  project_id: string;
  project_name: string;
  status: string;
  stage_label: string;
  created_at: number;
  updated_at: number;
  duration_s: number;
  started_by: StartedBy;
  about: string;
  reason: string;
  next_step: string;
};

export type LineState = "waiting" | "failed" | "partial" | "held" | "running" | "" | "off";
export type LineRow = HoldState & {
  id: string;
  name: string;
  version_label: string;
  project_id: string;
  enabled: boolean;
  stages: string[];
  state: LineState;
  runs_this_week: number;
  reason: string;
  last_run: { id: string; status: string; created_at: number } | null;
};

export type RunFailure = {
  stage_id: string; step: string; about: string; reason: string; next_step: string; published: string;
  /** It may already be public: a retry could publish it twice, so the page asks first. */
  check_first: boolean; expired: boolean;
  job_said: string; technical: string; operation: string; can_retry: boolean; retry_label: string; can_restart: boolean;
};
export type RunFacts = RunRow & {
  failure: RunFailure | null;
  waiting: WaitingItem | null;
  stuck: { reason: string; next_step: string; technical: string } | null;
};

export type AttentionOverview = {
  generated_at: number;
  projects: ProjectActivity[];
  totals: { lines: number; runs_today: number; running: number; held: number; waiting: number; waiting_here: number; failed: number; partial: number };
  waiting: WaitingItem[];
  failed: FailedItem[];
  held: HeldItem[];
  hidden: { dismissed: number; older: number; off: number; failure_days: number };
  recent: RunRow[];
};

const BASE = "/api/attention";
const run = (runId: string, action = "") => `${BASE}/runs/${encodeURIComponent(runId)}${action}`;

function query(path: string, values: Record<string, string | number | undefined>): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value !== undefined && value !== "") params.set(key, String(value));
  return params.size ? `${path}?${params}` : path;
}

/** Every page reads these answers, so one that is not what it should be is an error to show, not a page that breaks. */
function complete<T>(value: T, key: keyof T): T {
  if (!value || !value[key]) throw new Error("The server's answer could not be read. Refresh the page.");
  return value;
}

export const attentionApi = {
  /** Everything the first screen needs, for every project of the workspace. */
  overview(keepMs = 0) {
    return shareRequest(`attention:${getActiveTenantId()}`, async () => complete(await apiRequest<AttentionOverview>(query(BASE, { since: startOfToday() })), "totals"), keepMs);
  },
  runs(filters: { projectId?: string; lineId?: string; status?: string; limit?: number }) {
    return apiRequest<{ items: RunRow[]; total: number }>(query(`${BASE}/runs`, {
      project_id: filters.projectId, line_id: filters.lineId, status: filters.status, limit: filters.limit,
    }));
  },
  lines(projectId: string) {
    return apiRequest<{ items: LineRow[]; project_name: string }>(query(`${BASE}/lines`, { project_id: projectId }));
  },
  async run(runId: string) { return complete(await apiRequest<RunFacts>(run(runId)), "started_by"); },
  dismiss(runId: string) { return apiRequest<void>(run(runId, "/dismiss"), { method: "POST" }); },
  /** Points to the open question in its chat again. It never answers the question. */
  remind(runId: string) { return apiRequest<{ status: string }>(run(runId, "/remind"), { method: "POST" }); },
  restart(runId: string) { return apiRequest<{ id: string; held: boolean }>(run(runId, "/restart"), { method: "POST" }); },
};
