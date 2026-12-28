/** @vitest-environment jsdom */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { WaitingItem } from "../../api/attentionClient";
import { approval } from "../../lib/assistantFixtures";
import { button, click, render, type } from "../../lib/testRender";

const { api, assistants, confirm } = vi.hoisted(() => ({ api: { me: vi.fn() }, assistants: { approvals: vi.fn(), answer: vi.fn() }, confirm: vi.fn() }));
class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }
vi.mock("../../api/client", () => ({ api, ApiError, getActiveTenantId: () => "t1", describeApiError: (_error: unknown, fallback: string) => fallback }));
vi.mock("../../api/assistantsClient", () => ({ assistantsApi: assistants }));
vi.mock("../../context/ConfirmContext", () => ({ confirmAction: confirm }));
const { AssistantQuestion } = await import("./AssistantQuestion");

const item = { id: "q1", chat_url: "https://t.me/example_bot" } as WaitingItem;
const answered = vi.fn(), closed = vi.fn();
const view = () => render(<AssistantQuestion item={item} onAnswered={answered} onClosed={closed} />);
const role = (name: string) => api.me.mockResolvedValue({ active_tenant_id: "t1", tenants: [{ id: "t1", role: name }] });

beforeEach(() => { role("admin"); assistants.approvals.mockResolvedValue([approval()]); assistants.answer.mockResolvedValue(approval({ state: "approved" })); confirm.mockResolvedValue(true); });
afterEach(() => { document.body.innerHTML = ""; vi.resetAllMocks(); });

it("shows the whole question, who asks and until when, and approves only after the confirmation", async () => {
  const { host, unmount } = await view();
  expect(host.textContent).toContain("Delete this line?\nLine: Sample line");
  expect(host.textContent).toContain("Asked byClaude");
  expect(host.textContent).toContain("Open until");
  confirm.mockResolvedValueOnce(false);
  await click(button(host, "Approve"));
  expect(assistants.answer).not.toHaveBeenCalled();
  await click(button(host, "Approve"));
  expect(assistants.answer).toHaveBeenCalledWith("q1", "approve", "");
  expect(answered).toHaveBeenCalled();
  unmount();
});

it("sends the reason with a refusal", async () => {
  const { host, unmount } = await view();
  await type(host.querySelector("textarea")!, "Keep it");
  await click(button(host, "Refuse"));
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ tone: "danger" }));
  expect(assistants.answer).toHaveBeenCalledWith("q1", "reject", "Keep it");
  unmount();
});

it("says why it cannot be answered here and links the chat", async () => {
  assistants.approvals.mockResolvedValue([approval({ can_answer_here: false, why_not: "This question can only be answered in Telegram." })]);
  const { host, unmount } = await view();
  expect(host.textContent).toContain("This question can only be answered in Telegram.");
  expect(button(host, "Approve")).toBeUndefined();
  expect(host.querySelector("a")?.getAttribute("href")).toBe("https://t.me/example_bot");
  unmount();
});

it("offers no buttons to someone who is not an administrator", async () => {
  role("editor");
  const { host, unmount } = await view();
  expect(host.textContent).toContain("Only an administrator can answer this question.");
  expect(button(host, "Approve")).toBeUndefined();
  unmount();
});

it("closes the question when somebody else answered it", async () => {
  assistants.answer.mockRejectedValue(new ApiError(409, "resolved"));
  const { host, unmount } = await view();
  await click(button(host, "Approve"));
  expect(host.textContent).toContain("Someone already answered this question");
  expect(button(host, "Approve")).toBeUndefined();
  expect(answered).not.toHaveBeenCalled();
  expect(closed).toHaveBeenCalled();
  unmount();
});

it("keeps the buttons after another failure, and handles a question that is gone or cannot load", async () => {
  assistants.answer.mockRejectedValue(new Error("down"));
  const first = await view();
  await click(button(first.host, "Approve"));
  expect(first.host.textContent).toContain("Your answer could not be saved.");
  expect(button(first.host, "Approve")).toBeDefined();
  first.unmount(); document.body.innerHTML = "";
  assistants.approvals.mockResolvedValue([]);
  const gone = await view();
  expect(gone.host.textContent).toContain("This question is closed.");
  gone.unmount(); document.body.innerHTML = "";
  assistants.approvals.mockRejectedValueOnce(new Error("no")).mockResolvedValue([approval()]);
  const failed = await view();
  expect(failed.host.textContent).toContain("The question could not be loaded.");
  await click(button(failed.host, "Try again"));
  expect(failed.host.textContent).toContain("Asked by");
  failed.unmount();
});
