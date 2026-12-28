/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { HealthItem, HealthState } from "../../api/healthClient";
import { ToastProvider } from "../ui";

const mocks = vi.hoisted(() => ({ health: vi.fn(), attention: vi.fn(), mute: vi.fn(), unmute: vi.fn(), refresh: vi.fn() }));
vi.mock("../../context/HealthContext", () => ({ useHealth: mocks.health }));
vi.mock("../../context/AttentionContext", () => ({ useAttention: mocks.attention }));
vi.mock("../../api/healthClient", async (original) => {
  const real = await original<typeof import("../../api/healthClient")>();
  return { ...real, healthApi: { mute: mocks.mute, unmute: mocks.unmute } };
});
const { HealthCard } = await import("./HealthCard");

const minuteAgo = () => new Date(Date.now() - 60_000).toISOString();
const problem = (more: Partial<HealthItem> = {}): HealthItem => ({ check_id: "runner", target: "main", name: "Container runner", status: "bad", summary: "The runner is not connected.", meaning: "No line can run.", action: "Start the runner again.", since: minuteAgo(), muted: false, ...more });
const state = (more: Partial<HealthState> = {}): HealthState => ({ ok: true, watching: true, summary: "Everything that is watched looks fine.", checked_at: minuteAgo(), needs_you: [], muted: [], notes: [], checks: [], ...more });

describe("HealthCard", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    mocks.attention.mockReturnValue({ data: null });
    for (const mock of [mocks.mute, mocks.unmute, mocks.refresh]) mock.mockReset().mockResolvedValue(undefined);
  });
  afterEach(() => { act(() => root.unmount()); document.body.innerHTML = ""; });
  async function show(data: HealthState | null, error = "", isAdmin = true) {
    mocks.health.mockReturnValue({ data, error, refresh: mocks.refresh });
    await act(async () => { root.render(<ToastProvider><HealthCard isAdmin={isAdmin} /></ToastProvider>); });
  }
  const button = (name: string) => Array.from(host.querySelectorAll("button")).find((item) => item.textContent === name || item.getAttribute("aria-label") === name)!;
  const click = async (name: string) => { await act(async () => { button(name).click(); }); };

  it("is one line when all is fine", async () => {
    await show(state());
    expect(host.textContent).toBe("Everything works. Checked 1 minute ago.");
  });

  it("says what is wrong, what it means, what to do and since when", async () => {
    await show(state({ ok: false, needs_you: [problem()] }));
    for (const text of ["Container runner", "Not working", "The runner is not connected.", "No line can run.", "What to do: Start the runner again.", "Since 1 minute ago"]) expect(host.textContent).toContain(text);
    expect(host.textContent).not.toContain("Everything works");
  });

  it("mutes for a day, a week or until turned on again, then reads again", async () => {
    await show(state({ ok: false, needs_you: [problem()] }));
    await click("For 1 day"); await click("For 1 week"); await click("Until turned on again");
    expect(mocks.mute.mock.calls).toEqual([["runner", "main", 24], ["runner", "main", 168], ["runner", "main", null]]);
    expect(mocks.refresh).toHaveBeenCalled();
  });

  it("lists muted problems with Unmute and does not claim that everything works", async () => {
    await show(state({ muted: [problem({ muted: true })] }));
    expect(host.textContent).toContain("Nothing new is wrong."); expect(host.textContent).toContain("1 muted problem");
    expect(host.textContent).not.toContain("Everything works");
    await click("Unmute Container runner");
    expect(mocks.unmute).toHaveBeenCalledWith("runner", "main");
  });

  it("gives members no mute buttons", async () => {
    await show(state({ ok: false, needs_you: [problem()], muted: [problem({ target: "other" })] }), "", false);
    expect(host.querySelector("button")).toBeNull(); expect(host.querySelector("a")).toBeNull();
  });

  it("says when the watch is off or has not looked", async () => {
    await show(state({ ok: false, watching: false, summary: "The health watch is switched off." }));
    expect(host.textContent).toContain("switched off, so nothing is being checked"); expect(host.textContent).not.toContain("Everything works");
    await show(state({ ok: false, watching: false, checked_at: null, summary: "The health watch has not looked yet." }));
    expect(host.textContent).toContain("has not looked yet");
    await show(state({ ok: false, watching: false, checked_at: new Date(Date.now() - 7_200_000).toISOString(), summary: "The health watch has not looked since 2027-01-01T00:00:00+00:00, so this may be out of date." }));
    expect(host.textContent).toContain("has not looked since 2 hours ago"); expect(host.textContent).not.toContain("2027");
  });

  it("does not claim all is well when something could not be checked", async () => {
    await show(state({ checks: [{ check_id: "disk", title: "Disk", status: "unknown", summary: "This could not be checked.", checked_at: null, alerts: true, muted: false }] }));
    expect(host.textContent).toContain("No problem found, but 1 thing could not be checked yet."); expect(host.textContent).not.toContain("Everything works");
  });

  it("speaks only of Lynewright itself while a line is failing", async () => {
    mocks.attention.mockReturnValue({ data: { totals: { failed: 1 } } });
    await show(state());
    expect(host.textContent).toContain("Lynewright itself is working.");
  });

  it("never gives an all-clear when loading failed", async () => {
    await show(null);
    expect(host.textContent).toContain("Checking that everything works");
    await show(null, "Service unavailable");
    expect(host.textContent).toContain("Could not check whether everything works");
    await click("Try again"); expect(mocks.refresh).toHaveBeenCalled();
    await show(state(), "Service unavailable");
    expect(host.textContent).toContain("Could not check just now"); expect(host.textContent).not.toContain("Everything works");
  });
});
