/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { HealthSettings, HealthState } from "../../api/healthClient";
import { ToastProvider } from "../ui";

const mocks = vi.hoisted(() => ({ status: vi.fn(), settings: vi.fn(), saveSettings: vi.fn(), mute: vi.fn(), unmute: vi.fn() }));
vi.mock("../../context/ProjectContext", () => ({ useProject: () => ({ projects: [{ project_id: "p1", name: "Project B" }] }) }));
vi.mock("../../api/healthClient", async (original) => ({ ...await original<typeof import("../../api/healthClient")>(), healthApi: mocks }));
const { HealthPanel, healthChanges } = await import("./HealthPanel");

const limit = { key: "disk_percent", label: "Disk warning", description: "", unit: "percent", minimum: 50, maximum: 99, default: 85, value: 85 };
const settings: HealthSettings = {
  enabled: true, quiet_from: "", quiet_to: "", timezone: "UTC", project_id: "", muted: [{ check_id: "disk", target: "", until: null }],
  numbers: [{ key: "interval_seconds", label: "Time between two looks", description: "How often.", unit: "seconds", minimum: 30, maximum: 3600, default: 60, value: 120 }],
  checks: [{ check_id: "disk", title: "Disk space", alerts: true, thresholds: [limit] }],
};
const status: HealthState = {
  ok: false, watching: true, summary: "", checked_at: new Date().toISOString(), needs_you: [], muted: [], notes: [],
  checks: [{ check_id: "disk", title: "Disk space", status: "warning", summary: "The disk is filling up.", checked_at: null, alerts: true, muted: true, items: [] }],
};
const draft = { enabled: true, project_id: "", quiet_from: "", quiet_to: "", timezone: "UTC", numbers: { interval_seconds: "120" }, thresholds: { disk_percent: "85" } };

describe("healthChanges", () => {
  it("sends only what changed, and null to restore a default", () => {
    expect(healthChanges(settings, draft)).toEqual({});
    expect(healthChanges(settings, { ...draft, quiet_from: "22:00", quiet_to: "07:00", numbers: { interval_seconds: "" }, thresholds: { disk_percent: "90" } }))
      .toEqual({ quiet_from: "22:00", quiet_to: "07:00", interval_seconds: null, thresholds: { disk_percent: 90 } });
    expect(healthChanges(settings, { ...draft, enabled: false, thresholds: { disk_percent: "" } })).toEqual({ enabled: false });
  });
});

describe("HealthPanel", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    mocks.status.mockReset().mockResolvedValue(status); mocks.settings.mockReset().mockResolvedValue(settings);
    mocks.saveSettings.mockReset(); mocks.unmute.mockReset().mockResolvedValue(undefined);
  });
  afterEach(() => { act(() => root.unmount()); document.body.innerHTML = ""; });
  const show = async () => { await act(async () => { root.render(<ToastProvider><HealthPanel /></ToastProvider>); }); };
  const submit = async () => { await act(async () => { host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); }); };
  async function type(id: string, value: string) {
    const input = host.querySelector<HTMLInputElement>(`#${id}`)!;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value); input.dispatchEvent(new Event("input", { bubbles: true })); });
  }

  it("shows each check, its limits with unit, range and default, and the muted list", async () => {
    await show();
    for (const text of ["Disk space", "Warning", "The disk is filling up.", "Disk warning (percent)", "From 50 to 99. Default 85.", "until turned on again"]) expect(host.textContent).toContain(text);
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="Unmute Disk space"]')!.click(); });
    expect(mocks.unmute).toHaveBeenCalledWith("disk", "");
  });

  it("saves only the changed limit and shows what the server says on an error, keeping the value", async () => {
    mocks.saveSettings.mockRejectedValue(new Error("Disk warning must be a whole number from 50 to 99 percent."));
    await show();
    await type("health-disk_percent", "200"); await submit();
    expect(mocks.saveSettings).toHaveBeenCalledWith({ thresholds: { disk_percent: 200 } });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("from 50 to 99 percent");
    expect(host.querySelector<HTMLInputElement>("#health-disk_percent")!.value).toBe("200");
  });

  it("sends nothing when nothing changed", async () => {
    await show(); await submit();
    expect(mocks.saveSettings).not.toHaveBeenCalled(); expect(host.textContent).toContain("Nothing changed.");
  });

  it("shows no empty form when loading failed", async () => {
    mocks.settings.mockRejectedValue(new Error("Service unavailable"));
    await show();
    expect(host.textContent).toContain("Service unavailable"); expect(host.querySelector("form")).toBeNull(); expect(host.textContent).toContain("Try again");
  });
});
