/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { assistants } = vi.hoisted(() => ({ assistants: { permissionGuide: vi.fn() } }));
vi.mock("../api/assistantsClient", () => ({ assistantsApi: assistants }));
const { api, setSessionToken } = vi.hoisted(() => ({
  api: { getMcpOAuthRequest: vi.fn(), decideMcpOAuthRequest: vi.fn() },
  setSessionToken: vi.fn(),
}));
vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return { ...actual, api, setSessionToken };
});

const { guide } = await import("../lib/assistantFixtures");
const { default: McpOAuthConsent } = await import("./McpOAuthConsent");

describe("MCP OAuth consent page", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div");
    document.body.appendChild(host);
    api.getMcpOAuthRequest.mockResolvedValue({
      request_id: "lwq_test",
      application_name: "Unverified Client Name",
      redirect_origin: "https://client.example.test",
      requested_scopes: ["system:read", "projects:create"],
      default_scopes: ["system:read"],
      account_email: "admin@example.test",
      expires_at: Date.now() / 1000 + 300,
    });
    assistants.permissionGuide.mockResolvedValue(guide);
    api.decideMcpOAuthRequest.mockResolvedValue({ redirect_to: "https://client.example.test/callback?code=redacted" });
  });

  afterEach(() => {
    act(() => root?.unmount());
    host.remove();
    vi.clearAllMocks();
  });

  it("shows the platform-wide disclosure, account, callback, and read defaults", async () => {
    await act(async () => {
      root = createRoot(host);
      root.render(<McpOAuthConsent requestId="lwq_test" />);
      await Promise.resolve();
    });

    expect(host.textContent).toContain("Unverified Client Name");
    expect(host.textContent).toContain("https://client.example.test");
    expect(host.textContent).toContain("admin@example.test");
    expect(host.textContent).toContain("Access applies across the platform");
    expect(host.textContent).toContain("is not verified");
    const scopes = host.querySelectorAll<HTMLInputElement>("fieldset input[type=checkbox]");
    expect(scopes[0].checked).toBe(true);
    expect(scopes[1].checked).toBe(false);
    expect(host.textContent).toContain("Allow access");
    expect(host.textContent).toContain("Cancel");
  });

  it("requires a fresh explicit confirmation before enabling write access", async () => {
    await act(async () => {
      root = createRoot(host);
      root.render(<McpOAuthConsent requestId="lwq_test" />);
      await Promise.resolve();
    });

    const writeScope = host.querySelectorAll<HTMLInputElement>("fieldset input[type=checkbox]")[1];
    await act(async () => writeScope.click());
    const allow = Array.from(host.querySelectorAll("button")).find((button) => button.textContent?.includes("Allow access"));
    expect(host.textContent).toContain("can change data or settings across the platform");
    expect(allow?.disabled).toBe(true);
    expect(api.decideMcpOAuthRequest).not.toHaveBeenCalled();

    const confirmation = Array.from(host.querySelectorAll<HTMLInputElement>("input[type=checkbox]")).find((input) => input.closest("label")?.textContent?.includes("I understand"));
    expect(confirmation).not.toBeNull();
    await act(async () => confirmation!.click());
    expect(allow?.disabled).toBe(false);

    await act(async () => writeScope.click());
    await act(async () => writeScope.click());
    const freshConfirmation = Array.from(host.querySelectorAll<HTMLInputElement>("input[type=checkbox]")).find((input) => input.closest("label")?.textContent?.includes("I understand"));
    expect(freshConfirmation?.checked).toBe(false);
    expect(allow?.disabled).toBe(true);
  });

  const open = async () => {
    await act(async () => { root = createRoot(host); root.render(<McpOAuthConsent requestId="lwq_test" />); await new Promise((resolve) => setTimeout(resolve, 0)); });
  };
  const press = async (label: string) => {
    await act(async () => { Array.from(host.querySelectorAll("button")).find((item) => item.textContent === label)!.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
  };
  const older = { id: "mcpgrant_old", application_name: "Older app", redirect_origins: ["https://client.example.test"], created_at: "2026-10-01 10:00:00",
    status: "signed_out", last_used_at: null, approved_scopes: ["system:read", "projects:create"], preselected_scopes: ["system:read", "projects:create"] };

  it("describes every area from the server and applies a ready-made choice", async () => {
    await open();
    expect(host.textContent).toContain("Platform information.");
    expect(host.textContent).toContain("Looks and changes nothing.");
    await press("Everything");
    expect(host.textContent).toContain("2 of 2 selected");
    expect(host.textContent).not.toContain("This replaces an earlier connection");
  });

  it("never preselects an earlier connection, and sends it only when chosen", async () => {
    const info = await api.getMcpOAuthRequest("lwq_test");
    api.getMcpOAuthRequest.mockResolvedValue({ ...info, replaceable_connections: [older] });
    api.decideMcpOAuthRequest.mockReturnValue(new Promise(() => undefined));
    await open();
    const picker = host.querySelector<HTMLSelectElement>("#mcp-oauth-replaces")!;
    expect(picker.value).toBe("");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(picker, older.id);
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(host.textContent).toContain("2 of 2 selected");
    await act(async () => Array.from(host.querySelectorAll("label")).find((item) => item.textContent?.includes("I understand"))!.querySelector("input")!.click());
    await press("Allow access");
    expect(api.decideMcpOAuthRequest).toHaveBeenCalledWith("lwq_test", { approved: true, scopes: ["system:read", "projects:create"], confirm_writes: true, replaces_connection_id: older.id });
  });

  it("shows the server's sentence when deciding conflicts", async () => {
    const { ApiError } = await import("../api/client");
    api.decideMcpOAuthRequest.mockRejectedValue(new ApiError(409, "That connection was already replaced. Reload this page and choose again."));
    await open();
    await press("Allow access");
    expect(host.textContent).toContain("That connection was already replaced.");
  });

  it("cannot allow access while the descriptions are missing, and can retry", async () => {
    assistants.permissionGuide.mockRejectedValueOnce(new Error("Unavailable"));
    await open();
    expect(host.textContent).toContain("cannot be allowed yet");
    expect(Array.from(host.querySelectorAll("button")).find((item) => item.textContent === "Allow access")!.disabled).toBe(true);
    await press("Try again");
    expect(host.textContent).toContain("Platform information.");
  });
});
