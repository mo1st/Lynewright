/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AttentionOverview } from "../api/attentionClient";
import { failedItem, overviewData, runRow, waitingItem } from "../lib/attentionFixtures";

const mocks = vi.hoisted(() => ({ attention: vi.fn(), checks: vi.fn(), dismiss: vi.fn(), refresh: vi.fn(), health: vi.fn() }));
vi.mock("../context/AttentionContext", () => ({ useAttention: mocks.attention }));
vi.mock("../context/HealthContext", () => ({ useHealth: mocks.health }));
vi.mock("../useSystemChecks", () => ({ useSystemChecks: mocks.checks }));
vi.mock("../api/attentionClient", () => ({ attentionApi: { dismiss: mocks.dismiss } }));
const { default: Overview } = await import("./Overview");

const TWO_PROJECTS = [
  { project_id: "project-1", name: "Default Project", lines: 1, runs_today: 1, running: 0, waiting: 0, failed: 0, held: 0, last_activity_at: 1 },
  { project_id: "project-2", name: "Second Project", lines: 1, runs_today: 1, running: 0, waiting: 0, failed: 1, held: 0, last_activity_at: 2 },
];

describe("Overview", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true; window.history.replaceState({}, "", "/overview");
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    mocks.health.mockReturnValue({ data: null });
    mocks.checks.mockReturnValue({ items: [], loading: false, error: "" }); mocks.refresh.mockReset().mockResolvedValue(undefined); mocks.dismiss.mockReset().mockResolvedValue(undefined);
  });
  afterEach(() => { act(() => root.unmount()); document.body.innerHTML = ""; });
  async function show(data: Partial<AttentionOverview> | null, state: { error?: string; loading?: boolean } = {}, health?: React.ReactNode) {
    mocks.attention.mockReturnValue({ data: data ? overviewData(data) : null, error: "", loading: false, refresh: mocks.refresh, ...state });
    await act(async () => { root.render(<Overview healthCard={health} />); });
  }
  const links = (label: string) => Array.from(host.querySelectorAll(`[aria-label="${label}"] a`));
  async function click(element: Element | null | undefined) { await act(async () => { element?.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); }); }

  it("shows the clear state without also rendering attention rows", async () => {
    await show({});
    expect(host.textContent).toContain("Nothing needs attention");
    expect(host.querySelector('[aria-label="Items needing attention"]')).toBeNull();
  });

  it("does not say that nothing needs attention under a health problem", async () => {
    mocks.health.mockReturnValue({ data: { needs_you: [{}] } });
    await show({});
    expect(host.textContent).not.toContain("Nothing needs attention");
  });

  it("shows a failure from another project with its reason and next step, and opens it there", async () => {
    await show({ projects: TWO_PROJECTS, failed: [failedItem({ project_id: "project-2", project_name: "Second Project", published: "No, nothing went public." })] });
    expect(host.textContent).not.toContain("Nothing needs attention"); expect(host.textContent).toContain("1 line failed");
    const card = host.querySelector('[aria-label="Failed lines"] li');
    for (const text of ["Demo line", "Prepare the output (step 2 of 3)", "The service did not answer.", "Retry this step once.", "Second Project", "nothing went public"]) expect(card?.textContent).toContain(text);
    await click(links("Failed lines")[0]);
    expect(window.location.pathname + window.location.search).toBe("/runs/run-failed?project=project-2");
  });

  it("lets the owner dismiss a failure without opening it", async () => {
    await show({ failed: [failedItem()] });
    await click(host.querySelector('button[aria-label="Dismiss Demo line"]'));
    expect(mocks.dismiss).toHaveBeenCalledWith("run-failed"); expect(mocks.refresh).toHaveBeenCalled(); expect(window.location.pathname).toBe("/overview");
  });

  it("lists a Telegram question with the place where it is answered, and does not count other waits as questions", async () => {
    await show({ waiting: [waitingItem({ answer_in: "telegram", chat_state: "sent", about: "Invoice" }), waitingItem({ id: "run-outside", kind: "input", answer_in: "run", title: "Wait for the invoice system" })] });
    expect(host.textContent).toContain("1 question waits for your answer");
    const rows = Array.from(host.querySelectorAll('[aria-label="Waiting for you"] li')).map((row) => row.textContent);
    expect(rows[0]).toContain("Answer in Telegram"); expect(rows[0]).toContain("Invoice"); expect(rows[1]).toContain("Waits for another system");
    await click(links("Waiting for you")[0]); expect(window.location.pathname + window.location.search).toBe("/reviews?item=run-waiting");
  });

  it("shortens long lists on request only", async () => {
    await show({ failed: Array.from({ length: 8 }, (_, index) => failedItem({ run_id: `run-${index}` })) });
    expect(links("Failed lines")).toHaveLength(5); expect(host.textContent).toContain("8 lines failed");
    await click(Array.from(host.querySelectorAll("button")).find((button) => button.textContent === "Show all 8")); expect(links("Failed lines")).toHaveLength(8);
  });

  it("does not claim that all is well when the state could not be read, and keeps the last known state", async () => {
    await show(null, { error: "Service unavailable" });
    expect(host.textContent).toContain("The overview could not be loaded"); expect(host.textContent).not.toContain("Nothing needs attention");
    await show({ failed: [failedItem()] }, { error: "Service unavailable" });
    expect(host.textContent).toContain("Not up to date"); expect(links("Failed lines")).toHaveLength(1);
  });

  it("keeps a place for the health card above everything else", async () => {
    await show({ failed: [failedItem()] }, {}, <p>Health card</p>);
    expect(host.textContent?.indexOf("Health card")).toBeLessThan(host.textContent?.indexOf("1 line failed") ?? 0);
  });

  it("shows recent runs with line, state, time, and run links", async () => {
    await show({ recent: [runRow({ id: "run-recent", line_name: "Daily check" })] });
    const row = links("Recent runs")[0];
    expect(row?.textContent).toContain("Daily check"); expect(row?.textContent).toContain("Done");
    await click(row);
    expect(window.location.pathname).toBe("/runs/run-recent");
  });

  it("links runner and integration drift attention to the matching integration", async () => {
    const runner = { integration: { id: "lynewright.integration.runner", name: "Runner" }, availability: { execution_plane: "container", runner_status: "disconnected" } } as never;
    const drift = { integration: { id: "lynewright.integration.drift", name: "Drift" }, availability: { execution_plane: "api", runner_status: "connected" }, provenance: { status: ["cata", "logue_drift"].join("") } } as never;
    mocks.checks.mockReturnValue({ items: [runner, drift], loading: false, error: "" });
    await show({});
    const rows = Array.from(host.querySelectorAll('[aria-label="Items needing attention"] li'));
    await click(rows.find((row) => row.textContent?.includes("Runner connection needed"))?.querySelector("a"));
    expect(window.location.pathname).toBe("/integrations/lynewright.integration.runner/runner");
    await click(rows.find((row) => row.textContent?.includes("Catalogue changes need review"))?.querySelector("a"));
    expect(window.location.pathname).toBe("/integrations/lynewright.integration.drift/overview");
  });
});
