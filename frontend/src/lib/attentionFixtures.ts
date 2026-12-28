/** Example answers of the attention service, shared by the tests of the pages that read it. */
import type { AttentionOverview, FailedItem, LineRow, RunFacts, RunRow, WaitingItem } from "../api/attentionClient";

const now = Math.floor(Date.now() / 1000);
const place = { line_id: "line-demo", line_name: "Demo line", version_label: "", project_id: "project-1", project_name: "Default Project" };

export function waitingItem(values: Partial<WaitingItem> = {}): WaitingItem {
  return { ...place, id: "run-waiting", kind: "review", answer_in: "dashboard", run_id: values.id ?? "run-waiting", stage_id: "review", title: "Review draft", about: "", since: now - 30,
    sent_at: null, expires_at: null, chat_state: "", can_remind: false, ...values };
}

export function failedItem(values: Partial<FailedItem> = {}): FailedItem {
  return { ...place, run_id: "run-failed", status: "failed", failed_at: now - 60, step: "Prepare the output (step 2 of 3)", about: "", reason: "The service did not answer.", next_step: "Retry this step once.",
    published: "", expired: false, running_again: false, ...values };
}

export function runRow(values: Partial<RunRow> = {}): RunRow {
  return { ...place, id: "run-1", status: "done", stage_label: "", created_at: now - 120, updated_at: now - 30, duration_s: 60, started_by: { kind: "person", name: "You" }, about: "", reason: "", next_step: "",
    held: false, held_at: null, held_by: "", hold_reason: "", hold_source: "", ...values };
}

export function lineRow(values: Partial<LineRow> = {}): LineRow {
  return { id: "line-demo", name: "Demo line", version_label: "", project_id: "project-1", enabled: true, stages: ["Draft", "Review draft"], state: "", runs_this_week: 0, reason: "", last_run: null, held: false, ...values };
}

export function runFacts(values: Partial<RunFacts> = {}): RunFacts { return { ...runRow(), failure: null, waiting: null, stuck: null, ...values }; }

export function overviewData(values: Partial<AttentionOverview> = {}): AttentionOverview {
  const waiting = values.waiting ?? []; const failed = values.failed ?? []; const held = values.held ?? [];
  return {
    generated_at: now, projects: [], waiting, failed, held, recent: [], hidden: { dismissed: 0, older: 0, off: 0, failure_days: 30 },
    totals: { lines: 0, runs_today: 0, running: 0, held: held.length, waiting: waiting.filter((item) => item.kind !== "input").length, waiting_here: waiting.filter((item) => item.answer_in === "dashboard").length,
      failed: failed.filter((item) => item.status === "failed").length, partial: failed.filter((item) => item.status !== "failed").length },
    ...values,
  };
}
