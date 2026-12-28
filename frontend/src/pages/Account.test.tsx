/** @vitest-environment jsdom */
import { act } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { button, click, render, type } from "../lib/testRender";

const { api, assistants, confirm } = vi.hoisted(() => ({ api: { changeMyPassword: vi.fn(), changeMyEmail: vi.fn() }, assistants: { signOutEverywhere: vi.fn() }, confirm: vi.fn() }));
vi.mock("../api/client", () => ({ api, describeApiError: (_error: unknown, fallback: string) => fallback }));
vi.mock("../api/assistantsClient", () => ({ assistantsApi: assistants }));
vi.mock("../context/ConfirmContext", () => ({ confirmAction: confirm }));
const { default: AccountPage } = await import("./Account");
const { ToastProvider } = await import("../components/ui/Feedback");

const signOut = vi.fn();
const user = { id: 1, email: "owner@example.test", role: "admin" } as never;
const page = () => render(<ToastProvider><AccountPage user={user} onSignOut={signOut} onUserUpdated={vi.fn()} /></ToastProvider>);
const box = (host: HTMLElement, label: string) => [...host.querySelectorAll("label")].find((item) => item.textContent?.includes(label))!.querySelector("input")!;

async function changePassword(host: HTMLElement) {
  for (const [id, value] of [["account-current-password", "old-password-123"], ["account-new-password", "new-password-1234"], ["account-confirm-password", "new-password-1234"]]) {
    await type(host.querySelector<HTMLInputElement>(`#${id}`)!, value);
  }
  await click(button(host, "Change password"));
}

beforeEach(() => confirm.mockResolvedValue(true));
afterEach(() => { document.body.innerHTML = ""; vi.resetAllMocks(); });

it("leaves AI apps alone with a password change unless asked", async () => {
  api.changeMyPassword.mockResolvedValue({ changed: true });
  const { host, unmount } = await page();
  expect(host.textContent).toContain("AI apps are the assistants you signed in and the access keys you made");
  await changePassword(host);
  expect(api.changeMyPassword).toHaveBeenCalledWith({ current_password: "old-password-123", new_password: "new-password-1234" });
  unmount();
});

it("disconnects AI apps with the password change and says how many", async () => {
  api.changeMyPassword.mockResolvedValue({ changed: true, apps_disconnected: 3 });
  const { host, unmount } = await page();
  await click(box(host, "Also disconnect my AI apps"));
  await changePassword(host);
  expect(api.changeMyPassword).toHaveBeenCalledWith(expect.objectContaining({ disconnect_apps: true }));
  expect(host.textContent).toContain("3 AI apps were disconnected.");
  unmount();
});

it("shows the count before leaving after signing out everywhere", async () => {
  assistants.signOutEverywhere.mockResolvedValue(1);
  const { host, unmount } = await page();
  await click(box(host, "Disconnect my AI apps when signing out"));
  await click(button(host, "Sign out everywhere"));
  expect(assistants.signOutEverywhere).toHaveBeenCalledWith({ keepCurrent: false, disconnectApps: true });
  expect(host.textContent).toContain("1 AI app was disconnected.");
  expect(signOut).not.toHaveBeenCalled();
  await click(button(host, "Sign in again"));
  expect(signOut).toHaveBeenCalled();
  unmount();
});

it("signs out at once without apps, keeps the person signed in on failure", async () => {
  assistants.signOutEverywhere.mockRejectedValueOnce(new Error("no")).mockResolvedValue(0);
  const { host, unmount } = await page();
  await click(button(host, "Sign out everywhere"));
  expect(host.textContent).toContain("Could not sign out everywhere.");
  expect(signOut).not.toHaveBeenCalled();
  await click(button(host, "Sign out everywhere"));
  expect(signOut).toHaveBeenCalled();
  unmount();
});
