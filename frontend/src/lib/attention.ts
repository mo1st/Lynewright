import type { LineRow, LineState, StartedBy, WaitingItem } from "../api/attentionClient";

const inProject = (path: string, projectId: string) => projectId ? `${path}${path.includes("?") ? "&" : "?"}project=${encodeURIComponent(projectId)}` : path;

/** The one rule for "waiting for you": a question, wherever it is answered. A run that waits for another system is not one. */
export function asksYou(item: WaitingItem): boolean { return item.kind !== "input"; }

export function runPath(runId: string, projectId = ""): string { return inProject(`/runs/${encodeURIComponent(runId)}`, projectId); }
export function linePath(lineId: string, projectId = ""): string { return inProject(`/lines/${encodeURIComponent(lineId)}`, projectId); }
export function runsPath(filters: { status?: string; line?: string; project?: string }): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) if (value) params.set(key, value);
  return `/runs${params.size ? `?${params}` : ""}`;
}

/** Where a person goes to deal with this item. A question for chat opens its read-only view, which leads to the chat. */
export function answerPath(item: WaitingItem): string {
  if (item.kind === "operator") return inProject("/reviews?area=operator", item.project_id);
  if (item.kind === "input") return runPath(item.run_id, item.project_id);
  return `/reviews?item=${encodeURIComponent(item.id)}`;
}

export function startedByText(value: StartedBy): string {
  if (value.kind === "automation") return value.name || "An automation";
  if (value.kind === "assistant") return value.name || "An assistant";
  if (value.kind === "person") return value.name || "A former user";
  return "Lynewright";
}

export function lineTitle(item: { line_name: string; version_label?: string }): string {
  return item.version_label ? `${item.line_name} (${item.version_label.toLowerCase()})` : item.line_name;
}

const ORDER: LineState[] = ["waiting", "failed", "partial", "held", "running", "", "off"];
const names = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

/** What needs a person first, then by name the way people count: 2 before 10. Newer versions of the same line first. */
export function sortLines(lines: LineRow[]): LineRow[] {
  return [...lines].sort((a, b) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state) || names.compare(a.name, b.name) || names.compare(b.version_label, a.version_label));
}

export function countText(count: number, one: string, many = `${one}s`): string { return `${count} ${count === 1 ? one : many}`; }
