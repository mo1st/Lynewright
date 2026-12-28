/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { apiMock } = vi.hoisted(() => ({ apiMock: { getResourceLimits: vi.fn(), saveResourceLimits: vi.fn() } }));
vi.mock("../../api/client", () => ({ api: apiMock, describeApiError: (error: unknown) => String(error) }));

const { ResourceLimitsPanel } = await import("./ResourceLimitsPanel");
const { ToastProvider } = await import("../ui/Feedback");

const GIB = 1_073_741_824;
const fields = [
  { key: "runtime_memory_bytes", lane: "runtime", label: "Memory per container", description: "Per container.", unit: "bytes", minimum: 134_217_728 },
  { key: "build_timeout_seconds", lane: "build", label: "Build time limit", description: "Per build.", unit: "seconds", minimum: 60 },
];
const worker = {
  worker_id: "dw_" + "a".repeat(32), tenant_id: "ten_default", name: "VPS worker", enabled: true,
  host: { memory_bytes: 8 * GIB, reserved_memory_bytes: 3 * GIB, cpu_millis: 4000 },
  runtime_usage: { runtimes: 1, reserved_memory_bytes: GIB / 2 },
  limits: [
    { key: "runtime_memory_bytes", available: true, configured: null, default: GIB, ceiling: 5 * GIB, effective: GIB },
    { key: "build_timeout_seconds", available: true, configured: null, default: 900, ceiling: 3600, effective: 900 },
  ],
  updated_at: null, updated_by: null,
};

async function render() {
  const host = document.createElement("div"); document.body.appendChild(host);
  await act(async () => { createRoot(host).render(<ToastProvider><ResourceLimitsPanel /></ToastProvider>); });
  return host;
}

function setValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("ResourceLimitsPanel", () => {
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.clearAllMocks();
    apiMock.getResourceLimits.mockResolvedValue({ workers: [worker], fields });
  });
  afterEach(() => { document.body.innerHTML = ""; });

  it("shows host size, defaults and ceilings in friendly units", async () => {
    const host = await render();
    expect(host.textContent).toContain("Server: 8 GiB memory, 4 cores. 3 GiB is kept back");
    expect(host.textContent).toContain("Default 1 GiB · ceiling 5 GiB · now 1 GiB (default)");
    expect(host.textContent).toContain("Default 15 minutes · ceiling 60 minutes");
  });

  it("sends only changed limits in raw units", async () => {
    apiMock.saveResourceLimits.mockResolvedValue({ ...worker, warnings: [] });
    const host = await render();
    const input = host.querySelector<HTMLInputElement>(`#${worker.worker_id}-runtime_memory_bytes`)!;
    await act(async () => { setValue(input, "2.5"); });
    await act(async () => { host.querySelector<HTMLButtonElement>("button[type=submit]")!.click(); });
    expect(apiMock.saveResourceLimits).toHaveBeenCalledWith(worker.worker_id, { runtime_memory_bytes: Math.round(2.5 * GIB) });
  });
});
