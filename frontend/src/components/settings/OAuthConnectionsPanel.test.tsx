/** @vitest-environment jsdom */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { guide } from "../../lib/assistantFixtures";
import { button, click, render } from "../../lib/testRender";

const { api, assistants, confirm } = vi.hoisted(() => ({
  api: { listMcpOAuthConnections: vi.fn(), revokeMcpOAuthConnection: vi.fn() },
  assistants: { permissionGuide: vi.fn(), changePermissions: vi.fn(), history: vi.fn() }, confirm: vi.fn(),
}));
class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }
vi.mock("../../api/client", () => ({ api, ApiError, describeApiError: (_error: unknown, fallback: string) => fallback }));
vi.mock("../../api/assistantsClient", () => ({ assistantsApi: assistants }));
vi.mock("../../context/ConfirmContext", () => ({ confirmAction: confirm }));
const { OAuthConnectionsPanel } = await import("./OAuthConnectionsPanel");
const { ToastProvider } = await import("../ui/Feedback");

const DAY = 86_400;
const now = Date.now() / 1000;
const codex = {
  id: "grant-codex", application_name: "Codex", account_email: "owner@example.test", approved_scopes: ["system:read"], created_at: "2026-10-26 10:00:00",
  revoked_at: null, can_add_permissions: true, status: "signed_in" as const, last_used_at: now - DAY, signed_in_until: now + 100 * DAY,
  reconnect_by: now + 100 * DAY, reconnect_soon: false,
};
const panel = () => render(<ToastProvider><OAuthConnectionsPanel /></ToastProvider>);
const box = (host: HTMLElement, label: string) => [...host.querySelectorAll("label")].find((item) => item.textContent?.includes(label))!.querySelector("input")!;

beforeEach(() => {
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [codex] });
  assistants.permissionGuide.mockResolvedValue(guide);
});
afterEach(() => { document.body.innerHTML = ""; vi.resetAllMocks(); });

it("says whether an assistant is signed in, when it was used and when it must reconnect", async () => {
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [
    { ...codex, reconnect_soon: true, reconnect_by: now + 5 * DAY, signed_in_until: now + 5 * DAY },
    { ...codex, id: "g2", application_name: "Gemini", status: "signed_out", last_used_at: null, reconnect_by: null },
    { ...codex, id: "g3", application_name: "Old app", status: "revoked", revoked_at: "2026-10-27 10:00:00" },
  ] });
  const { host, unmount } = await panel();
  expect(host.textContent).toContain("Signed in");
  expect(host.textContent).toContain("Last used yesterday.");
  expect(host.textContent).toContain("Soon: it must be connected again by");
  expect(host.textContent).toContain("Reconnect soon");
  expect(host.textContent).toContain("It is signed out. Connect it again from the app.");
  expect(host.textContent).toContain("Not used yet.");
  expect(host.textContent).toContain("System: See system information");
  expect(host.textContent).not.toContain("Old app");
  await click(button(host, "Show 1 ended"));
  expect(host.textContent).toContain("Old app");
  unmount();
});

it("revokes only the confirmed connection", async () => {
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [codex, { ...codex, id: "grant-gemini", application_name: "Gemini" }] });
  api.revokeMcpOAuthConnection.mockResolvedValue({ ...codex, revoked_at: "2026-10-26 11:00:00", status: "revoked" });
  const { host, unmount } = await panel();
  confirm.mockResolvedValueOnce(false);
  await click(button(host, "Revoke connection"));
  expect(api.revokeMcpOAuthConnection).not.toHaveBeenCalled();
  confirm.mockResolvedValueOnce(true);
  await click(button(host, "Revoke connection"));
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Revoke Codex?", confirmLabel: "Revoke connection" }));
  expect(api.revokeMcpOAuthConnection).toHaveBeenCalledExactlyOnceWith("grant-codex");
  expect([...host.querySelectorAll("button")].filter((item) => item.textContent === "Revoke connection")).toHaveLength(1);
  unmount();
});

it("saves added write permissions only after the confirmation", async () => {
  assistants.changePermissions.mockResolvedValue({ ...codex, approved_scopes: ["system:read", "social:publish"] });
  const { host, unmount } = await panel();
  await click(button(host, "Edit permissions"));
  expect(button(host, "Save permissions")!.disabled).toBe(true);
  await click(box(host, "social:publish"));
  expect(host.textContent).toContain("You are adding 1 permission that can change things");
  expect(button(host, "Save permissions")!.disabled).toBe(true);
  await click(box(host, "I understand"));
  await click(button(host, "Save permissions"));
  expect(assistants.changePermissions).toHaveBeenCalledWith("grant-codex", { scopes: ["system:read", "social:publish"], current_scopes: ["system:read"], confirm_writes: true });
  expect(host.textContent).toContain("Permissions saved.");
  unmount();
});

it("shows the newer permissions when the page was out of date", async () => {
  assistants.changePermissions.mockRejectedValue(new ApiError(409, "changed"));
  const { host, unmount } = await panel();
  await click(button(host, "Edit permissions"));
  await click(box(host, "social:publish"));
  await click(box(host, "I understand"));
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [{ ...codex, approved_scopes: ["system:read", "vps:patch"] }] });
  await click(button(host, "Save permissions"));
  expect(host.textContent).toContain("Someone changed these permissions while this was open.");
  expect(box(host, "vps:patch").checked).toBe(true);
  expect(box(host, "social:publish").checked).toBe(false);
  expect(button(host, "Save permissions")!.disabled).toBe(true);
  unmount();
});

it("does not let someone else add permissions", async () => {
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [{ ...codex, can_add_permissions: false }] });
  const { host, unmount } = await panel();
  await click(button(host, "Edit permissions"));
  expect(box(host, "social:publish").disabled).toBe(true);
  expect(box(host, "system:read").disabled).toBe(false);
  unmount();
});

it("shows the change history, and says when it cannot be loaded", async () => {
  assistants.history.mockRejectedValueOnce(new Error("no")).mockResolvedValue({ changes: [{ action: "permissions_changed", changed_by: "owner@example.test", changed_at: now, added: ["social:publish"], removed: [] }] });
  const { host, unmount } = await panel();
  await click(button(host, "History"));
  expect(host.textContent).toContain("The history could not be loaded.");
  await click(button(host, "Try again"));
  expect(host.textContent).toContain("Added: Social accounts: Publish");
  unmount();
});

it("shows a failed load with a retry action, and keeps the list when only the names fail", async () => {
  api.listMcpOAuthConnections.mockRejectedValue(new Error("Unavailable"));
  const failed = await panel();
  expect(failed.host.querySelector('[role="alert"]')?.textContent).toContain("could not be loaded");
  expect(failed.host.textContent).toContain("Refresh connections");
  expect(failed.host.textContent).not.toContain("No connected assistants");
  failed.unmount(); document.body.innerHTML = "";
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [codex] });
  assistants.permissionGuide.mockRejectedValue(new Error("no"));
  const partial = await panel();
  expect(partial.host.textContent).toContain("system:read");
  expect(button(partial.host, "Edit permissions")!.disabled).toBe(true);
  partial.unmount();
});

it("says when nothing is connected", async () => {
  api.listMcpOAuthConnections.mockResolvedValue({ connections: [] });
  const { host, unmount } = await panel();
  expect(host.textContent).toContain("No connected assistants");
  unmount();
});
