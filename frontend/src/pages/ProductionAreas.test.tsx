/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProductionLine, ProductionRun, ProductionStageItems } from "../api/productionLinesClient";
import { lineRow, overviewData, runFacts, runRow, waitingItem } from "../lib/attentionFixtures";

const mocks = vi.hoisted(() => ({
  line: vi.fn(), lineRows: vi.fn(), runRows: vi.fn(), runFacts: vi.fn(), remind: vi.fn(), restart: vi.fn(), attention: vi.fn(), refresh: vi.fn(), confirm: vi.fn(), operations: vi.fn(), run: vi.fn(), start: vi.fn(), updateLine: vi.fn(), continue: vi.fn(), cancel: vi.fn(), retry: vi.fn(), stageItems: vi.fn(), retryFailedItems: vi.fn(), reviewItems: vi.fn(), submitReview: vi.fn(), holdRun: vi.fn(), releaseRun: vi.fn(), holdLine: vi.fn(), releaseLine: vi.fn(), listIntegrations: vi.fn(), navigate: vi.fn(), toast: vi.fn(),
}));
vi.mock("../api/productionLinesClient", () => ({ productionLinesApi: {
  line: mocks.line, operations: mocks.operations, run: mocks.run, start: mocks.start, updateLine: mocks.updateLine, continue: mocks.continue, cancel: mocks.cancel, retry: mocks.retry, stageItems: mocks.stageItems, retryFailedItems: mocks.retryFailedItems, reviewItems: mocks.reviewItems, submitReview: mocks.submitReview, holdRun: mocks.holdRun, releaseRun: mocks.releaseRun, holdLine: mocks.holdLine, releaseLine: mocks.releaseLine,
} }));
vi.mock("../api/attentionClient", () => ({ attentionApi: { lines: mocks.lineRows, runs: mocks.runRows, run: mocks.runFacts, remind: mocks.remind, restart: mocks.restart } }));
vi.mock("../components/production/AssistantQuestion", () => ({ AssistantQuestion: ({ item }: { item: { id: string } }) => <p data-assistant-question>{item.id}</p> }));
vi.mock("../context/ConfirmContext", () => ({ confirmAction: mocks.confirm }));
vi.mock("../context/AttentionContext", () => ({ useAttention: mocks.attention }));
vi.mock("../api/integrationManagementClient", () => ({ integrationManagementApi: { list: mocks.listIntegrations } }));
vi.mock("../router", () => ({ navigate: mocks.navigate }));
vi.mock("../context/ProjectContext", () => ({ useProject: () => ({ projectId: "project-1", projects: [{ project_id: "project-1", name: "Default Project" }] }) }));
vi.mock("../components/ui", async (importOriginal) => ({ ...(await importOriginal<typeof import("../components/ui")>()), useToast: () => ({ addToast: mocks.toast }) }));

const now = Math.floor(Date.now() / 1000);
const image = { media_id: "image-1", name: "Preview.png", content_type: "image/png", kind: "preview" as const, url: "https://media.example.test/preview.png" };
const line: ProductionLine = { id: "line-demo", name: "Demo line", project_id: "project-1", enabled: true, updated_at: now, definition: { stages: [
  { id: "draft", kind: "operation", contract: "lynewright.demo.writer", operation: "write" },
  { id: "review", kind: "gate:review", label: "Review draft" },
] } };
function makeRun(id: string, status: string = "waiting", kind: "review" | "choice" = "review"): ProductionRun {
  const choices = [{ id: "approve", label: "Approve", description: "Continue the line." }, { id: "revise", label: "Revise", description: "Return to editing." }];
  return { id, line_id: line.id, project_id: "project-1", status, current_stage: status === "waiting" ? "review" : "draft", context: { vars: {} }, created_at: now - 120, updated_at: now - 30,
    stages: [{ stage_id: "draft", status: "done", attempts: 1, started_at: now - 120, ended_at: now - 60, duration_s: 60, output_ref: "", output: { text: "A short draft." }, progress: {}, error: "" },
      { stage_id: "review", status: status === "waiting" ? "waiting" : "done", attempts: 1, started_at: now - 30, ended_at: null, duration_s: null, output_ref: "", output: kind === "choice" ? { items: choices } : { items: [{ id: "draft-item", title: "Draft title", text: "A short review text.", description: "A sample to review.", label: "Draft item", caption: "A sample to review.", media_previews: [image] }] }, progress: {}, error: "" }],
    timeline: [{ id: 1, type: "run.started", stage_id: "", detail: {}, actor_id: "admin@example.test", created_at: now - 120 }] };
}
const waitingRun = makeRun("run-waiting");
const choiceRun = makeRun("run-choice", "waiting", "choice");
const itemLine: ProductionLine = { ...line, definition: { stages: [
  { id: "batch", kind: "for_each", label: "Repeat operation" },
  { id: "shape", kind: "map", label: "Shape output" },
] } };
const itemRun: ProductionRun = { ...makeRun("run-items", "done_with_errors"), current_stage: "", stages: [
  { stage_id: "batch", status: "done_with_errors", attempts: 1, started_at: now - 120, ended_at: now - 20, duration_s: 100, output_ref: "", output: { total: 3, succeeded: 1, failed: 1, skipped: 1, results_ref: "run-items:batch" }, progress: {}, error: "" },
] };
const stageItems: ProductionStageItems = { total: 3, succeeded: 1, failed: 1, skipped: 1, results_ref: "run-items:batch", items: [
  { item_index: 0, status: "succeeded", input: { value: "first" }, output: { value: "Result" }, error: "", attempts: 1, started_at: now - 120, ended_at: now - 80 },
  { item_index: 1, status: "failed", input: { value: "second" }, output: null, error: "Temporary failure", attempts: 1, started_at: now - 90, ended_at: now - 50 },
] };
const integrations = { items: [{ integration: { id: "lynewright.integration.demo-writer", name: "Demo Writer" }, availability: { runner_status: "connected" }, management: { sections: [] } }] } as never;

describe("Production areas", () => {
  let host: HTMLDivElement; let root: Root;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    window.history.replaceState({}, "", "/lines");
    mocks.line.mockResolvedValue(line); mocks.lineRows.mockResolvedValue({ items: [lineRow()], project_name: "Default Project" }); mocks.runRows.mockReset().mockResolvedValue({ items: [runRow({ id: "run-waiting", status: "waiting", stage_label: "Review draft" })], total: 1 }); mocks.runFacts.mockResolvedValue(runFacts({ id: "run-waiting", status: "waiting" }));
    mocks.confirm.mockReset().mockResolvedValue(true); mocks.retry.mockReset(); mocks.continue.mockReset(); mocks.submitReview.mockReset(); mocks.remind.mockReset().mockResolvedValue({ status: "sent" }); mocks.restart.mockReset().mockResolvedValue({ id: "run-new", held: false }); ask(waitingItem());
    mocks.operations.mockResolvedValue({ items: [{ operation_id: "op-1", integration_id: "lynewright.integration.demo-writer", kind: "native", contract: "lynewright.demo.writer", operation: "write", description: "Write a draft", schema: { type: "object", properties: {} } }] });
    mocks.run.mockResolvedValue(waitingRun); mocks.start.mockResolvedValue(waitingRun); mocks.updateLine.mockImplementation(async (_id: string, value: Partial<ProductionLine>) => ({ ...line, ...value }));
    mocks.continue.mockResolvedValue({ ...waitingRun, status: "done" }); mocks.cancel.mockResolvedValue({ ...waitingRun, status: "cancelled" }); mocks.retry.mockResolvedValue(waitingRun); mocks.stageItems.mockResolvedValue(stageItems); mocks.retryFailedItems.mockResolvedValue({ ...itemRun, status: "running", current_stage: "batch" }); mocks.reviewItems.mockResolvedValue({ items: [] }); mocks.submitReview.mockResolvedValue({ result: {}, run: { ...waitingRun, status: "done" } }); mocks.listIntegrations.mockResolvedValue(integrations);
    mocks.navigate.mockReset(); mocks.toast.mockReset();
  });
  afterEach(() => { act(() => root.unmount()); document.body.innerHTML = ""; vi.useRealTimers(); vi.restoreAllMocks(); });
  function ask(...waiting: ReturnType<typeof waitingItem>[]) { mocks.attention.mockReturnValue({ data: overviewData({ waiting }), error: "", loading: false, refresh: mocks.refresh.mockResolvedValue(undefined) }); }
  async function render(node: React.ReactNode) { await act(async () => { root.render(node); for (let turn = 0; turn < 6; turn += 1) await Promise.resolve(); }); }
  function click(element: Element | null) { if (!element) throw new Error("Missing click target"); act(() => element.dispatchEvent(new MouseEvent("click", { bubbles: true }))); }
  function change(element: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null, value: string) { if (!element) throw new Error("Missing field"); act(() => { const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value")?.set; setter?.call(element, value); element.dispatchEvent(new Event(element instanceof HTMLSelectElement ? "change" : "input", { bubbles: true })); }); }

  it("shows the lines table and opens line detail from a row click", async () => {
    const { LinesPage } = await import("./ProductionAreas"); await render(<LinesPage projectId="project-1" projectName="Default Project" />);
    expect(host.querySelector('[aria-label="Production lines"]')).not.toBeNull(); expect(host.textContent).toContain("Demo line"); expect(host.textContent).toContain("Review draft");
    click(host.querySelector("tbody tr")); expect(mocks.navigate).toHaveBeenCalledWith("/lines/line-demo");
  });

  const button = (text: string) => Array.from(document.querySelectorAll("button")).find((item) => item.textContent?.trim() === text) ?? null;
  async function press(text: string) { await act(async () => { button(text)?.dispatchEvent(new MouseEvent("click", { bubbles: true })); await Promise.resolve(); await Promise.resolve(); }); }
  async function submitForm() { await act(async () => { document.querySelector('[role="dialog"] form')?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); await Promise.resolve(); await Promise.resolve(); }); }
  const held = { held: true, held_at: now, held_by: "admin@example.test", hold_reason: "Fixing the worker.", hold_source: "run" };

  it("holds a run with a reason, shows it as held, and releases it", async () => {
    const running = { ...makeRun("run-held", "running"), stages: [{ ...makeRun("run-held").stages[0], status: "failed" }] };
    mocks.run.mockResolvedValue(running); mocks.holdRun.mockResolvedValue({ ...running, ...held }); mocks.releaseRun.mockResolvedValue(running);
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-held" projectId="project-1" projectName="Default Project" />);
    expect(button("Retry")).not.toBeNull(); click(button("Hold"));
    expect(button("Hold run")?.hasAttribute("disabled")).toBe(true);
    change(document.querySelector('[role="dialog"] input'), "Fixing the worker."); await submitForm();
    expect(mocks.holdRun).toHaveBeenCalledWith("run-held", "Fixing the worker.");
    expect(host.textContent).toContain("This run is on hold"); expect(host.textContent).toContain("Fixing the worker."); expect(button("Retry")).toBeNull();
    await press("Release"); expect(mocks.releaseRun).toHaveBeenCalledWith("run-held"); expect(host.textContent).not.toContain("on hold");
  });

  it("holds a line with its active runs and releases it", async () => {
    const heldLine = { ...line, ...held, hold_source: "automatic", hold_reason: "The last 3 runs failed." };
    mocks.holdLine.mockImplementation(async () => { mocks.line.mockResolvedValue(heldLine); return heldLine; });
    mocks.releaseLine.mockImplementation(async () => { mocks.line.mockResolvedValue(line); return line; });
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    click(button("Hold")); change(document.querySelector('[role="dialog"] input:not([type="checkbox"])'), "Wait");
    click(document.querySelector('[role="dialog"] [role="switch"], [role="dialog"] input[type="checkbox"]')); await submitForm();
    expect(mocks.holdLine).toHaveBeenCalledWith("line-demo", "Wait", true);
    expect(host.textContent).toContain("This line is on hold"); expect(host.textContent).toContain("Held automatically");
    await press("Release"); expect(mocks.releaseLine).toHaveBeenCalledWith("line-demo"); expect(host.textContent).not.toContain("on hold");
  });

  it("shows line Runs and Settings tabs, hides Trends, and starts from the dialog", async () => {
    window.history.replaceState({}, "", "/lines/line-demo");
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    expect(host.textContent).toContain("Demo Writer"); expect(host.textContent).toContain("Runs"); expect(host.textContent).not.toContain("Trends");
    click(Array.from(host.querySelectorAll('[role="tab"]')).find((tab) => tab.textContent === "Settings") ?? null);
    expect(host.querySelector('[aria-label="Line settings"]')).not.toBeNull(); expect(mocks.navigate).toHaveBeenCalledWith("/lines/line-demo?tab=settings");
    click(Array.from(host.querySelectorAll("button")).find((button) => button.textContent?.includes("Start run")) ?? null);
    expect(host.querySelector('[role="dialog"]')).not.toBeNull();
    change(host.querySelector("#line-var-name-0"), "topic"); change(host.querySelector("#line-var-value-0"), "Weekly report");
    click(Array.from(host.querySelectorAll('[role="dialog"] button')).find((button) => button.textContent?.includes("Start run")) ?? null);
    await act(async () => { await Promise.resolve(); });
    expect(mocks.start).toHaveBeenCalledWith("line-demo", "project-1", { topic: "Weekly report" });
  });

  it("asks for the values a line cannot run without, and says when there are none", async () => {
    window.history.replaceState({}, "", "/lines/line-demo");
    mocks.line.mockResolvedValue({ ...line, inputs: { required: [{ name: "look.level", stages: ["write"] }, { name: "topic", stages: ["write"] }] } });
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    click(button("Start run"));
    expect(host.querySelector<HTMLInputElement>("#line-var-name-0")?.value).toBe("topic"); expect(host.querySelector("#line-var-name-1")).toBeNull();
    expect(host.querySelector<HTMLInputElement>("#line-var-value-0")?.required).toBe(true); expect(host.textContent).toContain("needs the values below");
    act(() => root.unmount()); root = createRoot(host);
    mocks.line.mockResolvedValue({ ...line, inputs: { required: [] } });
    await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />); click(button("Start run"));
    expect(host.textContent).toContain("needs no values"); expect(host.querySelector<HTMLInputElement>("#line-var-value-0")?.required).toBe(false);
  });

  it("asks for a file where a step needs one, and starts with a stored or a new file", async () => {
    window.history.replaceState({}, "", "/lines/line-demo");
    const { api } = await import("../api/client");
    vi.spyOn(api, "listManagedMedia").mockResolvedValue({ items: [
      { id: "med_1", name: "prices.csv", content_type: "text/csv", project_id: "project-1", created_at: "2026-12-30 10:00:00", bytes: 1, integration_id: "" },
      { id: "med_2", name: "other.csv", content_type: "text/csv", project_id: "project-2", created_at: "2026-12-30 10:00:00", bytes: 1, integration_id: "" }] });
    mocks.operations.mockResolvedValue({ items: [{ operation_id: "op-1", kind: "native", contract: "lynewright.demo.writer", operation: "write", description: "", schema: { type: "object", properties: { body: { type: "object", properties: { list: { type: "string", format: "lynewright-upload" } } } } } }] });
    mocks.line.mockResolvedValue({ ...line, inputs: { required: [{ name: "prices", stages: ["draft"] }] }, definition: { stages: [{ ...line.definition.stages[0], args_template: { body: { list: "{{run.vars.prices}}" } } }] } });
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    click(button("Start run")); await act(async () => { for (let turn = 0; turn < 6; turn += 1) await Promise.resolve(); });
    const chooser = host.querySelector<HTMLSelectElement>("#line-var-value-0")!;
    expect([...chooser.options].map((option) => option.textContent?.split(" (")[0])).toEqual(["Choose a file…", "prices.csv"]);
    expect(host.querySelector('input[type="file"]')).not.toBeNull();
    change(chooser, "med_1");
    await act(async () => { host.querySelector("form#line-start-form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(mocks.start).toHaveBeenCalledWith("line-demo", "project-1", { prices: "med_1" });
  });

  it("saves the per-line assistant review policy in line Settings", async () => {
    window.history.replaceState({}, "", "/lines/line-demo");
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    click(Array.from(host.querySelectorAll('[role="tab"]')).find((tab) => tab.textContent === "Settings") ?? null);
    change(host.querySelector<HTMLSelectElement>("#line-review-access"), "dashboard_or_assistant");
    await act(async () => { await Promise.resolve(); });
    expect(mocks.updateLine).toHaveBeenCalledWith("line-demo", { definition: expect.objectContaining({ review_by: "dashboard_or_assistant" }) });
  });

  it("marks per-item stages with ×N and gives map stages a shape icon", async () => {
    mocks.line.mockResolvedValue(itemLine);
    window.history.replaceState({}, "", "/lines/line-demo");
    const { LineDetailPage } = await import("./ProductionAreas"); await render(<LineDetailPage lineId="line-demo" projectId="project-1" projectName="Default Project" />);
    expect(host.querySelector('[data-stage-kind="for_each"]')?.textContent).toContain("×N");
    expect(host.querySelector('[data-stage-kind="map"] [data-stage-icon="shape"] svg')).not.toBeNull();
  });

  it("filters runs and pauses active polling when the tab is hidden", async () => {
    vi.useFakeTimers();
    let hidden = false; vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const { RunsPage } = await import("./ProductionAreas"); await render(<RunsPage projectId="project-1" projectName="Default Project" />);
    expect(host.querySelector('[aria-label="Production runs"]')).not.toBeNull();
    change(host.querySelector("#run-status-filter"), "waiting"); expect(mocks.navigate).toHaveBeenCalledWith("/runs?status=waiting");
    await act(async () => { await Promise.resolve(); });
    const initialCalls = mocks.runRows.mock.calls.length; expect(mocks.runRows).toHaveBeenLastCalledWith(expect.objectContaining({ projectId: "project-1", status: "waiting" }));
    hidden = true; act(() => document.dispatchEvent(new Event("visibilitychange")));
    await act(async () => { await vi.advanceTimersByTimeAsync(5100); });
    expect(mocks.runRows.mock.calls.length).toBe(initialCalls);
  });

  it("expands a stage output with formatted JSON in run detail", async () => {
    window.history.replaceState({}, "", "/runs/run-waiting"); mocks.run.mockResolvedValue(waitingRun);
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-waiting" projectId="project-1" projectName="Default Project" />);
    expect(host.textContent).toContain("Timeline"); expect(host.textContent).toContain("Run id");
    const firstStage = host.querySelector("button[aria-expanded]"); if (firstStage?.getAttribute("aria-expanded") !== "true") click(firstStage);
    const json = Array.from(host.querySelectorAll("details")).find((item) => item.textContent?.includes("View formatted JSON")); expect(json?.querySelector("pre")?.textContent).toContain("A short draft");
    click(host.querySelector('[role="tab"][aria-selected="false"]')); expect(host.querySelector('[aria-label="Run output"]')).not.toBeNull();
  });

  it("shows item status, input, output links, progress, filtering, and failed-item retry", async () => {
    window.history.replaceState({}, "", "/runs/run-items?tab=items");
    mocks.run.mockResolvedValue(itemRun); mocks.line.mockResolvedValue(itemLine);
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-items" projectId="project-1" projectName="Default Project" />);
    expect(host.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe("Items");
    expect(host.querySelector('progress[aria-label="Repeat operation item progress"]')?.getAttribute("max")).toBe("3");
    expect(host.querySelector('[aria-label="Items for Repeat operation"]')).not.toBeNull();
    expect(host.textContent).toContain("Temporary failure"); expect(host.querySelector('a[href="#item-output-0"]')?.textContent).toBe("View output");
    change(host.querySelector("#items-status-filter"), "failed");
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(mocks.stageItems).toHaveBeenLastCalledWith("run-items", "batch", "failed");
    click(Array.from(host.querySelectorAll("button")).find((button) => button.textContent === "Retry failed items") ?? null);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(mocks.retryFailedItems).toHaveBeenCalledWith("run-items", "batch");
  });

  it("renders media_refs in an expanded run stage as an image preview", async () => {
    const mediaRun: ProductionRun = { ...waitingRun, stages: waitingRun.stages.map((stage) => stage.stage_id === "draft" ? { ...stage, output: { media_refs: [{ url: "https://media.example.test/generated.png", name: "Generated PNG", content_type: "image/png" }] } } : stage) };
    mocks.run.mockResolvedValue(mediaRun);
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-waiting" projectId="project-1" projectName="Default Project" />);
    expect(host.querySelector('img[src="https://media.example.test/generated.png"]')?.getAttribute("alt")).toBe("Generated PNG");
  });

  it("keeps expanded stage content inside its card and opens media thumbnails in a preview dialog", async () => {
    const mediaRun: ProductionRun = { ...waitingRun, stages: waitingRun.stages.map((stage) => stage.stage_id === "draft" ? { ...stage, output: { media_refs: [{ url: "https://media.example.test/generated.png", name: "Generated PNG", content_type: "image/png" }] } } : stage) };
    mocks.run.mockResolvedValue(mediaRun);
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-waiting" projectId="project-1" projectName="Default Project" />);
    const card = host.querySelector("[data-stage-card]"); const content = card?.querySelector("[data-stage-expanded-content]");
    expect(card).not.toBeNull(); expect(content).not.toBeNull(); expect(card?.contains(content ?? null)).toBe(true);
    click(host.querySelector('button[aria-label="Preview Generated PNG"]'));
    expect(host.querySelector('[role="dialog"] img[src="https://media.example.test/generated.png"]')).not.toBeNull();
  });

  it("shows review media previews in the waiting stage on run detail", async () => {
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-waiting" projectId="project-1" projectName="Default Project" />);
    const reviewStage = Array.from(host.querySelectorAll("button[aria-expanded]")).find((button) => button.textContent?.includes("Review draft")); click(reviewStage ?? null);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(host.querySelector('img[src="https://media.example.test/preview.png"]')).not.toBeNull();
  });

  it("uses a two-pane review queue, shows item content, and collects a reason inline before rejection", async () => {
    ask(waitingItem(), waitingItem({ id: "run-waiting-2" }));
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    expect(host.querySelector('[aria-label="Waiting review queue"]')).not.toBeNull(); expect(host.querySelector('[aria-label="Focused review"]')).not.toBeNull(); expect(host.querySelector('img[src="https://media.example.test/preview.png"]')).not.toBeNull();
    expect(host.textContent).toContain("Draft title"); expect(host.textContent).toContain("A short review text."); expect(host.textContent).toContain("A sample to review."); expect(host.textContent).toContain("Waiting since"); expect(host.textContent).toContain("Run");
    expect(host.querySelector("#review-reject-reason")).toBeNull();
    const reject = Array.from(host.querySelectorAll("button")).find((button) => button.textContent?.trim() === "Reject"); click(reject ?? null);
    expect(host.querySelector("#review-reject-reason")).not.toBeNull();
    change(host.querySelector("#review-reject-reason"), "Needs a correction");
    click(Array.from(host.querySelectorAll("button")).find((button) => button.textContent?.includes("Confirm rejection")) ?? null);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(mocks.continue).toHaveBeenCalledWith("run-waiting", { approved: false, items: [{ id: "draft-item", decision: "refused", reason: "Needs a correction" }] });
  });

  it("supports j/k and a confirmation before approval", async () => {
    mocks.run.mockImplementation(async (id: string) => makeRun(id)); ask(waitingItem(), waitingItem({ id: "run-next" }));
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    const queueButtons = host.querySelectorAll('[aria-label="Waiting review queue"] button'); expect(queueButtons).toHaveLength(2);
    const firstFocused = host.querySelector('[aria-label="Waiting review queue"] [aria-current="true"]');
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "j", bubbles: true })); });
    expect(host.querySelector('[aria-label="Waiting review queue"] [aria-current="true"]')).not.toBe(firstFocused);
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true })); });
    expect(host.querySelector('[role="dialog"]')?.textContent).toContain("Approve this review?");
    click(Array.from(host.querySelectorAll('[role="dialog"] button')).find((button) => button.textContent?.includes("Approve")) ?? null);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(mocks.continue).toHaveBeenCalled();
  });

  it("renders choice gates as radio cards", async () => {
    mocks.run.mockResolvedValue(choiceRun); ask(waitingItem({ id: "run-choice", kind: "choice" }));
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    expect(host.querySelector('[role="radiogroup"][aria-label="Choose an option"]')).not.toBeNull();
    click(host.querySelector('input[name="review-choice"]')?.parentElement ?? null); click(Array.from(host.querySelectorAll("button")).find((button) => button.textContent === "Continue") ?? null);
    await act(async () => { await Promise.resolve(); }); expect(mocks.continue).toHaveBeenCalledWith("run-choice", { choice: { id: "approve", label: "Approve", description: "Continue the line." } });
  });

  it("lists a Telegram review with its content but never offers a decision for it", async () => {
    ask(waitingItem({ answer_in: "telegram", chat_state: "sent", can_remind: true, sent_at: now - 60, chat_url: "https://t.me/example_bot" }));
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    const panel = host.querySelector('section[aria-label="Answer in Telegram"]');
    expect(panel).not.toBeNull(); expect(host.textContent).toContain("Draft title"); expect(host.querySelector("[data-review-actions]")).toBeNull();
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true })); }); expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(panel?.querySelector("a")?.getAttribute("href")).toBe("https://t.me/example_bot");
    await press("Send a reminder"); expect(mocks.remind).toHaveBeenCalledWith("run-waiting"); expect(mocks.continue).not.toHaveBeenCalled();
  });

  it("opens an assistant's question as such, without any review buttons", async () => {
    ask(waitingItem({ id: "q1", kind: "assistant", answer_in: "dashboard", run_id: "", line_name: "" }));
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    expect(host.querySelector("[data-assistant-question]")?.textContent).toBe("q1");
    expect(host.querySelector("[data-review-actions]")).toBeNull();
    expect(host.querySelector('section[aria-label="Answer in Telegram"]')).toBeNull();
  });

  it("asks for a confirmation before approving something that could not be seen", async () => {
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />);
    expect(button("Approve")?.hasAttribute("disabled")).toBe(false);
    act(() => { host.querySelector('img[src="https://media.example.test/preview.png"]')?.dispatchEvent(new Event("error")); });
    expect(host.textContent).toContain("Preview could not load."); expect(button("Approve")?.hasAttribute("disabled")).toBe(true);
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true })); }); expect(document.querySelector('[role="dialog"]')).toBeNull();
    click(host.querySelector('input[type="checkbox"]')); expect(button("Approve")?.hasAttribute("disabled")).toBe(false);
    click(button("Retry")); act(() => { host.querySelector('img[src="https://media.example.test/preview.png"]')?.dispatchEvent(new Event("load")); });
    expect(host.textContent).not.toContain("You have not seen everything"); expect(button("Approve")?.hasAttribute("disabled")).toBe(false);
  });

  it("never swaps the question on screen when the list refreshes", async () => {
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />); expect(button("Approve")).not.toBeNull();
    mocks.run.mockImplementation(async (id: string) => makeRun(id)); ask(waitingItem({ id: "run-other" })); await render(<ReviewsPage />);
    expect(host.textContent).toContain("This question is closed"); expect(button("Approve")).toBeNull();
    await press("Next question"); await render(<ReviewsPage />); expect(button("Approve")).not.toBeNull();
  });

  it("does not offer a decision when the run has moved on or its content could not be read", async () => {
    mocks.run.mockResolvedValue({ ...waitingRun, current_stage: "draft" });
    const { ReviewsPage } = await import("./ProductionAreas"); await render(<ReviewsPage />); expect(button("Approve")).toBeNull();
    mocks.run.mockRejectedValue(new Error("Gone")); act(() => root.unmount()); root = createRoot(host); await render(<ReviewsPage />);
    expect(host.textContent).toContain("The content could not be loaded"); expect(button("Approve")).toBeNull();
  });

  const failure = { stage_id: "render", step: "Prepare the output (step 2 of 2)", about: "Invoice", reason: "The service did not answer.", next_step: "Retry this step once.", published: "No, nothing went public.", check_first: false, expired: false,
    job_said: "", technical: "HTTP 503 from upstream", operation: "demo.render", can_retry: true, retry_label: "Retry this step", can_restart: true };
  const failedRun: ProductionRun = { ...makeRun("run-failed", "failed"), current_stage: "render", stages: [makeRun("run-failed").stages[0], { ...makeRun("run-failed").stages[0], stage_id: "render", status: "failed", output: {}, error: "HTTP 503 from upstream" }] };

  it("says what failed, why and what to do first, and opens the failed step", async () => {
    mocks.run.mockResolvedValue(failedRun); mocks.runFacts.mockResolvedValue(runFacts({ id: "run-failed", status: "failed", failure }));
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-failed" projectId="project-1" projectName="Default Project" />);
    const card = host.querySelector('section[aria-label="What went wrong"]');
    for (const text of ["Prepare the output (step 2 of 2)", "Invoice", "The service did not answer.", "Retry this step once.", "nothing went public"]) expect(card?.textContent).toContain(text);
    expect(card?.querySelector("details")?.hasAttribute("open")).toBe(false); expect(card?.querySelector("details")?.textContent).toContain("HTTP 503");
    const open = Array.from(host.querySelectorAll('button[aria-expanded="true"]')); expect(open).toHaveLength(1); expect(open[0].textContent).toContain("Failed");
    expect(host.textContent?.split("run-failed")).toHaveLength(2);
    await press("Retry this step"); expect(mocks.retry).toHaveBeenCalledWith("run-failed", "render");
  });

  it("asks before it retries something that may already be public", async () => {
    mocks.run.mockResolvedValue(failedRun); mocks.runFacts.mockResolvedValue(runFacts({ id: "run-failed", status: "failed", failure: { ...failure, check_first: true } }));
    const { RunDetailPage } = await import("./ProductionAreas"); await render(<RunDetailPage runId="run-failed" projectId="project-1" projectName="Default Project" />);
    mocks.confirm.mockResolvedValueOnce(false); await press("Retry this step"); expect(mocks.retry).not.toHaveBeenCalled();
    mocks.confirm.mockResolvedValueOnce(true); await press("Retry this step"); expect(mocks.retry).toHaveBeenCalledWith("run-failed", "render");
  });

  it("shows why runs failed and who started them in the list", async () => {
    mocks.runRows.mockResolvedValue({ items: [runRow({ id: "run-failed", status: "failed", stage_label: "Prepare the output", reason: "The service did not answer.", started_by: { kind: "automation", name: "Every morning" } })], total: 240 });
    const { RunsPage } = await import("./ProductionAreas"); await render(<RunsPage projectId="project-1" projectName="Default Project" />);
    for (const text of ["Prepare the output: The service did not answer.", "Every morning", "Newest 1 of 240 runs"]) expect(host.textContent).toContain(text);
    expect(host.querySelector("tbody td[data-label='Started by']")).not.toBeNull();
  });

  it("puts lines that need a person first and filters them", async () => {
    mocks.lineRows.mockResolvedValue({ items: [lineRow({ id: "a", name: "Line 10" }), lineRow({ id: "b", name: "Line 2" }), lineRow({ id: "c", name: "Zebra", state: "failed", reason: "The service did not answer." })], project_name: "" });
    const { LinesPage } = await import("./ProductionAreas"); await render(<LinesPage projectId="project-1" projectName="Default Project" />);
    const names = () => Array.from(host.querySelectorAll("tbody tr strong")).map((item) => item.textContent);
    expect(names()).toEqual(["Zebra", "Line 2", "Line 10"]); expect(host.textContent).toContain("The service did not answer.");
    change(host.querySelector("#line-state-filter"), "failed"); expect(names()).toEqual(["Zebra"]); expect(mocks.navigate).toHaveBeenCalledWith("/lines?status=failed");
  });
});
