/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { apiMock } = vi.hoisted(() => ({ apiMock: { getRuntimeLimits: vi.fn(), saveRuntimeLimits: vi.fn() } }));
vi.mock("../../api/client", () => ({ api: apiMock, describeApiError: (error: unknown) => String(error) }));

const { RuntimeLimitsPanel } = await import("./RuntimeLimitsPanel");
const { ToastProvider } = await import("../ui/Feedback");

const overview = {
  limits: [
    { key: "ai_writer_budget_seconds", label: "AI writer step time", description: "Per step.", unit: "seconds", minimum: 60, maximum: 1200, default: 300, configured: null, effective: 300, enforced_in: "x" },
    { key: "codex_job_timeout_seconds", label: "CLI runner job time", description: "Per job.", unit: "seconds", minimum: 30, maximum: 900, default: 280, configured: null, effective: 280, enforced_in: "y" },
  ],
  read_only: [{ key: "run_context_bytes", label: "Run context size", value: 65536, unit: "bytes", enforced_in: "z", reason: "Shared bound." }],
  updated_at: null, updated_by: null,
};

async function render() {
  const host = document.createElement("div"); document.body.appendChild(host);
  await act(async () => { createRoot(host).render(<ToastProvider><RuntimeLimitsPanel /></ToastProvider>); });
  return host;
}

function setValue(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("RuntimeLimitsPanel", () => {
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.clearAllMocks();
    apiMock.getRuntimeLimits.mockResolvedValue(overview);
  });
  afterEach(() => { document.body.innerHTML = ""; });

  it("shows defaults, maximums and fixed limits with their reason", async () => {
    const host = await render();
    expect(host.textContent).toContain("Default 300 s (5 min) · maximum 1200 s (20 min) · now 300 s (5 min) (default)");
    expect(host.textContent).toContain("Run context size: 65536 bytes.");
    expect(host.textContent).toContain("Shared bound.");
  });

  it("sends only changed limits", async () => {
    apiMock.saveRuntimeLimits.mockResolvedValue(overview);
    const host = await render();
    await act(async () => { setValue(host.querySelector<HTMLInputElement>("#limit-ai_writer_budget_seconds")!, "900"); });
    await act(async () => { host.querySelector<HTMLButtonElement>("button[type=submit]")!.click(); });
    expect(apiMock.saveRuntimeLimits).toHaveBeenCalledWith({ ai_writer_budget_seconds: 900 });
  });

  it("refuses values above the maximum without calling the API", async () => {
    const host = await render();
    await act(async () => { setValue(host.querySelector<HTMLInputElement>("#limit-ai_writer_budget_seconds")!, "5000"); });
    await act(async () => { host.querySelector<HTMLButtonElement>("button[type=submit]")!.click(); });
    expect(apiMock.saveRuntimeLimits).not.toHaveBeenCalled();
    expect(host.textContent).toContain("between 60 and 1200 seconds");
  });
});
