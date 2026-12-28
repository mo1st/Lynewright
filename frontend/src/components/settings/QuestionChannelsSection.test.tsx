/** @vitest-environment jsdom */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { preferences } from "../../lib/assistantFixtures";
import { button, click, render, type } from "../../lib/testRender";

const { assistants, confirm, navigate } = vi.hoisted(() => ({ assistants: { preferences: vi.fn(), savePreference: vi.fn() }, confirm: vi.fn(), navigate: vi.fn() }));
vi.mock("../../api/client", () => ({ describeApiError: (_error: unknown, fallback: string) => fallback }));
vi.mock("../../api/assistantsClient", () => ({ assistantsApi: assistants }));
vi.mock("../../context/ConfirmContext", () => ({ confirmAction: confirm }));
vi.mock("../../router", () => ({ navigate }));
const { QuestionChannelsSection } = await import("./QuestionChannelsSection");
const { ToastProvider } = await import("../ui/Feedback");

const section = () => render(<ToastProvider><QuestionChannelsSection /></ToastProvider>);
const select = (host: HTMLElement, id: string) => host.querySelector<HTMLSelectElement>(`#${id}`)!;
const disabled = (host: HTMLElement, id: string) => [...select(host, id).options].filter((item) => item.disabled).map((item) => item.value);

beforeEach(() => { assistants.preferences.mockResolvedValue(preferences()); assistants.savePreference.mockResolvedValue(preferences()); });
afterEach(() => { document.body.innerHTML = ""; vi.resetAllMocks(); });

it("marks a project without a chat and does not offer a dead end there", async () => {
  const { host, unmount } = await section();
  expect(host.textContent).toContain("No Telegram chat linked");
  expect(disabled(host, "ask-project-p2")).toEqual(["telegram", "telegram_enforced"]);
  expect(disabled(host, "ask-project-p1")).toEqual([]);
  expect(host.textContent).toContain("You have 30 minutes to answer, and an approval can be used for 60 minutes.");
  await click(host.querySelector<HTMLAnchorElement>('a[href="/settings/limits"]'));
  expect(navigate).toHaveBeenCalledWith("/settings/limits");
  unmount();
});

it("saves a choice and removes it again with Automatic for an assistant", async () => {
  assistants.savePreference.mockResolvedValue(preferences({ clients: [{ id: "c1", name: "Claude", kind: "app", channel: "client" }] }));
  const { host, unmount } = await section();
  await type(select(host, "ask-client-c1"), "client");
  expect(assistants.savePreference).toHaveBeenLastCalledWith("client", "c1", "client");
  await type(select(host, "ask-client-c1"), "auto");
  expect(assistants.savePreference).toHaveBeenLastCalledWith("client", "c1", null);
  unmount();
});

it("warns before a choice some project cannot receive, and before loosening an enforced one", async () => {
  const { host, unmount } = await section();
  confirm.mockResolvedValueOnce(false);
  await type(select(host, "ask-workspace-all"), "telegram");
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Some projects have no Telegram chat" }));
  expect(assistants.savePreference).not.toHaveBeenCalled();
  unmount(); document.body.innerHTML = "";
  assistants.preferences.mockResolvedValue(preferences({ workspace: { channel: "telegram_enforced" } }));
  const enforced = await section();
  expect(enforced.host.textContent).toContain("wins over every choice below");
  confirm.mockResolvedValueOnce(true);
  await type(select(enforced.host, "ask-workspace-all"), "auto");
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Allow other ways to answer?" }));
  expect(assistants.savePreference).toHaveBeenLastCalledWith("workspace", "", "auto");
  enforced.unmount();
});

it("keeps the stored choice when saving fails, and offers a retry when loading fails", async () => {
  assistants.savePreference.mockRejectedValue(new Error("no"));
  const { host, unmount } = await section();
  await type(select(host, "ask-client-c1"), "client");
  expect(host.textContent).toContain("That choice could not be saved.");
  expect(select(host, "ask-client-c1").value).toBe("auto");
  unmount(); document.body.innerHTML = "";
  assistants.preferences.mockRejectedValueOnce(new Error("no"));
  const failed = await section();
  expect(failed.host.textContent).toContain("These settings could not be loaded.");
  await click(button(failed.host, "Try again"));
  expect(failed.host.textContent).toContain("Whole workspace");
  failed.unmount();
});
