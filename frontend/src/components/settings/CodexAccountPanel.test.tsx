/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiRequest = vi.hoisted(() => vi.fn());
const confirm = vi.hoisted(() => ({ answer: true }));
vi.mock("../../api/client", () => ({ apiRequest }));
vi.mock("../../context/ConfirmContext", () => ({ confirmAction: async () => confirm.answer }));
const { CodexAccountPanel } = await import("./CodexAccountPanel");

describe("Codex account panel", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div"); document.body.appendChild(host);
    apiRequest.mockReset(); confirm.answer = true;
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); });

  async function render() {
    root = createRoot(host);
    await act(async () => { root.render(<CodexAccountPanel />); });
  }
  const button = (label: string) => [...host.querySelectorAll("button")].find((item) => item.textContent?.includes(label));

  it("offers sign-out when signed in and then shows sign-in", async () => {
    apiRequest.mockImplementation(async (path: string) =>
      path.endsWith("/logout") ? { logged_in: false } : { logged_in: true });
    await render();
    expect(button("Sign in to Codex")).toBeUndefined();
    await act(async () => { button("Sign out to switch account")!.click(); });
    expect(apiRequest).toHaveBeenCalledWith("/api/ai/providers/codex/auth/logout", { method: "POST" });
    expect(button("Sign in to Codex")).toBeDefined();
    expect(button("Sign out to switch account")).toBeUndefined();
  });

  it("does nothing when the owner cancels", async () => {
    apiRequest.mockResolvedValue({ logged_in: true });
    confirm.answer = false;
    await render();
    await act(async () => { button("Sign out to switch account")!.click(); });
    expect(apiRequest).toHaveBeenCalledTimes(1);
    expect(button("Sign out to switch account")).toBeDefined();
  });

  it("shows the server's refusal, for example during a generation", async () => {
    apiRequest.mockImplementation(async (path: string) => {
      if (path.endsWith("/logout")) throw new Error("Wait for active generations before signing out");
      return { logged_in: true };
    });
    await render();
    await act(async () => { button("Sign out to switch account")!.click(); });
    expect(host.textContent).toContain("Wait for active generations before signing out");
    expect(button("Sign out to switch account")).toBeDefined();
  });
});
