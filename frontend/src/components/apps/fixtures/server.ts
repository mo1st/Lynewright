/** A small server for tests: answers by “METHOD path”, and a list of what was asked. */
import type { AppDetail, AppVersion } from "../../../api/apps";

export type Call = { method: string; path: string; query: URLSearchParams; body: unknown };
type Answer = unknown | ((call: Call) => unknown);
export class Refused {
  status: number;
  detail: string;
  constructor(status: number, detail: string) { this.status = status; this.detail = detail; }
}

export function fakeServer(answers: Record<string, Answer>) {
  const calls: Call[] = [];
  const fetcher = async (input: string | URL | Request, init: RequestInit = {}) => {
    const url = new URL(String(input), "http://localhost");
    const call: Call = { method: (init.method ?? "GET").toUpperCase(), path: url.pathname, query: url.searchParams, body: init.body ? JSON.parse(String(init.body)) : undefined };
    calls.push(call);
    const known = answers[`${call.method} ${call.path}`];
    const answer = typeof known === "function" ? (known as (call: Call) => unknown)(call) : known;
    const refused = answer instanceof Refused ? answer : answer === undefined ? new Refused(404, "Not found") : null;
    return new Response(JSON.stringify(refused ? { detail: refused.detail } : answer), { status: refused?.status ?? 200, headers: { "Content-Type": "application/json" } });
  };
  return { fetcher, calls, sent: (method: string, path: string) => calls.filter((call) => call.method === method && call.path === path).map((call) => call.body) };
}

export const version = (change: Partial<AppVersion> = {}): AppVersion => ({
  id: "ver_1", number: 1, state: "waiting_for_approval", in_use: false, plan_sha256: "a".repeat(64), source_sha256: "b".repeat(64), source_bytes: 1200, source_commit: "",
  plan: { language: "python", mode: "recipe", kind: "service", argv: ["python", "app.py"], port: 8000, speaks: "openapi", hosts: ["api.example.com"], build_hosts: ["pypi.org"], system_packages: [], environment: { MODE: "small" }, secrets: [], data_path: "/data", limits: { cpu_millis: 1000, memory_mb: 512, data_mb: 1024, build_minutes: 20 } },
  explain: ["It is a page that people open in a browser.", "It may reach api.example.com and nothing else."], questions: [], warnings: [], problems: [], draft: {}, command_lines: [], commands_sha256: "", changed_commands: [], runs_on: { id: "help_1", name: "Office computer" }, can_approve: true, can_start: false, approved_by: null, approved_at: null, error_code: "", error: "", log_tail: "", created_at: 1_790_000_000, ...change,
});
export const app = (change: Partial<AppDetail> = {}): AppDetail => ({
  id: "app_1", slug: "bookings", name: "Bookings", about: "Customers book a time.", source: { kind: "starter", ref: "collect" }, state: "waiting_for_approval", state_text: "Look at it and say yes.", desired: "stopped", kind: "service", language: "python",
  current_version: null, next_version: { id: "ver_1", number: 1, state: "waiting_for_approval" }, helper: null, open_mode: "private", can_open: false, integration_id: null, connection_outdated: false, memory_mb: null, cpu_percent: null, restarts: 0, created_at: 1_790_000_000, updated_at: 1_790_000_000,
  versions: [version()], events: [{ kind: "created", detail: {}, at: 1_790_000_000 }], ...change,
});
export const runningApp = (change: Partial<AppDetail> = {}): AppDetail => app({
  state: "running", state_text: "It runs.", desired: "running", current_version: { id: "ver_2", number: 2 }, next_version: null, helper: { id: "help_1", name: "Office computer", connected: true }, can_open: true, memory_mb: 120, cpu_percent: 1,
  versions: [version({ id: "ver_2", number: 2, state: "running", in_use: true, can_approve: false, can_start: true, approved_at: 1_790_000_100, approved_by: "Owner" }), version({ state: "replaced", can_approve: false, can_start: true, approved_at: 1_790_000_000, approved_by: "Owner" })], ...change,
});
export const helpers = (change: Record<string, unknown> = {}) => ({ enabled: true, ready: true, message: "", helpers: [{ helper_id: "help_1", name: "Office computer", ready: true, connected: true, problems: [], seen_at: 1_790_000_000, platform: "linux/amd64", apps: 2, running_apps: 1, max_apps: 10, memory_mb: 8192, memory_used_mb: 900, memory_promised_mb: 1024, cpu_millis: 4000, disk_free_mb: 40_000, opens_apps: true }], ...change });
