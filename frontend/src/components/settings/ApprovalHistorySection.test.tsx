/** @vitest-environment jsdom */
import { afterEach, expect, it, vi } from "vitest";
import { approval } from "../../lib/assistantFixtures";
import { render } from "../../lib/testRender";

const { assistants } = vi.hoisted(() => ({ assistants: { approvals: vi.fn() } }));
vi.mock("../../api/client", () => ({ describeApiError: (_error: unknown, fallback: string) => fallback }));
vi.mock("../../api/assistantsClient", () => ({ assistantsApi: assistants }));
vi.mock("../../router", () => ({ navigate: vi.fn() }));
const { ApprovalHistorySection } = await import("./ApprovalHistorySection");
afterEach(() => { document.body.innerHTML = ""; vi.resetAllMocks(); });

it("tells apart approved, used, expired and refused, and counts what still waits", async () => {
  assistants.approvals.mockResolvedValue([
    approval(), approval({ id: "a", state: "approved", answered_at: "2026-10-26T10:05:00Z", answered_by: "Telegram", usable_until: "2026-10-26T11:05:00Z" }),
    approval({ id: "b", state: "used", outcome: "done", answered_at: "2026-10-26T10:05:00Z", answered_by: "owner@example.test" }),
    approval({ id: "c", state: "expired" }), approval({ id: "d", state: "refused", reason: "Not today", answered_at: "2026-10-26T10:05:00Z" }),
  ]);
  const { host, unmount } = await render(<ApprovalHistorySection />);
  for (const text of ["1 question waits for an answer", "Approved, not used yet", "Answered", "in Telegram", "Can be used until", "The action was carried out.",
    "in the dashboard by owner@example.test", "Nobody answered in time.", "Refused", "Reason: Not today"]) expect(host.textContent).toContain(text);
  expect(host.querySelectorAll('ul[aria-label="Recent decisions"] > li')).toHaveLength(4);
  unmount();
});

it("shows empty and failed states", async () => {
  assistants.approvals.mockResolvedValue([]);
  const empty = await render(<ApprovalHistorySection />);
  expect(empty.host.textContent).toContain("No decisions yet");
  empty.unmount(); document.body.innerHTML = "";
  assistants.approvals.mockRejectedValue(new Error("no"));
  const failed = await render(<ApprovalHistorySection />);
  expect(failed.host.querySelector('[role="alert"]')?.textContent).toBe("Recent decisions could not be loaded.");
  expect(failed.host.textContent).not.toContain("Loading");
  failed.unmount();
});
