/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { announceChange, shareRequest } from "../lib/sharedRequest";
import { overviewData, waitingItem } from "../lib/attentionFixtures";
import { navigate } from "../router";

const mocks = vi.hoisted(() => ({ overview: vi.fn(), me: vi.fn(), projects: vi.fn(), setProject: vi.fn() }));
vi.mock("../api/attentionClient", () => ({ attentionApi: { overview: mocks.overview } }));
vi.mock("../api/client", () => ({ api: { me: mocks.me, listTenantProjects: mocks.projects }, getActiveTenantId: () => "tenant-1", setActiveProjectId: mocks.setProject }));
const { AttentionProvider, REFRESH_MS, useAttention } = await import("./AttentionContext");
const { ProjectProvider, useProject } = await import("./ProjectContext");

const project = (id: string, last: number | null) => ({ project_id: id, name: id, lines: 0, runs_today: 0, running: 0, waiting: 0, failed: 0, held: 0, last_activity_at: last });

describe("live dashboard state", () => {
  let host: HTMLDivElement; let root: Root; let hidden = false;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.useFakeTimers(); hidden = false; vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    window.localStorage.clear(); window.history.replaceState({}, "", "/overview");
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    mocks.overview.mockReset().mockResolvedValue(overviewData({ projects: [project("quiet", 10), project("busy", 90)] }));
    mocks.me.mockResolvedValue({ tenants: [{ id: "tenant-1", default_project_id: "quiet" }] }); mocks.projects.mockResolvedValue([{ project_id: "quiet" }, { project_id: "busy" }]);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.restoreAllMocks(); });
  const wait = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

  describe("counts", () => {
    function Count() { const { data, error } = useAttention(); return <p>{data ? `${data.totals.waiting} waiting` : "nothing"} {error}</p>; }
    const mount = async () => { await act(async () => { root.render(<AttentionProvider><Count /></AttentionProvider>); }); await wait(); };

    it("reads again on a timer only while the page is on screen, and at once when it comes back", async () => {
      await mount(); expect(host.textContent).toContain("0 waiting"); expect(mocks.overview).toHaveBeenCalledTimes(1);
      mocks.overview.mockResolvedValue(overviewData({ waiting: [waitingItem()] }));
      await wait(REFRESH_MS); expect(host.textContent).toContain("1 waiting");
      hidden = true; const calls = mocks.overview.mock.calls.length; await wait(REFRESH_MS * 3); expect(mocks.overview).toHaveBeenCalledTimes(calls);
      hidden = false; act(() => { document.dispatchEvent(new Event("visibilitychange")); }); await wait(); expect(mocks.overview).toHaveBeenCalledTimes(calls + 1);
    });

    it("reads again after a change made here, once for several requests", async () => {
      await mount(); act(() => { announceChange(); announceChange(); }); await wait(1000);
      expect(mocks.overview).toHaveBeenCalledTimes(2);
    });

    it("keeps the last state when a refresh fails", async () => {
      await mount(); mocks.overview.mockRejectedValue(new Error("Service unavailable")); await wait(REFRESH_MS);
      expect(host.textContent).toContain("0 waiting"); expect(host.textContent).toContain("Service unavailable");
    });
  });

  describe("project choice", () => {
    let select: (id: string) => void = () => undefined;
    function Current() { const { projectId, selectProject } = useProject(); select = selectProject; return <p>{projectId || "none"}</p>; }
    const mount = async () => { await act(async () => { root.render(<ProjectProvider><Current /></ProjectProvider>); }); await wait(); };

    it("opens the project with the latest activity when nothing was chosen, and does not store that as a choice", async () => {
      await mount(); expect(host.textContent).toBe("busy"); expect(window.localStorage.length).toBe(0);
    });

    it("ignores what the previous version stored by itself", async () => {
      window.localStorage.setItem("lynewright.active-project:tenant-1", "quiet"); await mount(); expect(host.textContent).toBe("busy");
    });

    it("remembers a choice, and a link opens another project without changing it", async () => {
      await mount(); act(() => select("quiet")); expect(host.textContent).toBe("quiet");
      act(() => navigate("/runs/run-1?project=busy")); expect(host.textContent).toBe("busy");
      act(() => root.unmount()); root = createRoot(host); window.history.replaceState({}, "", "/overview"); await mount(); expect(host.textContent).toBe("quiet");
    });

    it("lets the picker win over the project in the address", async () => {
      window.history.replaceState({}, "", "/runs?project=quiet"); await mount(); expect(host.textContent).toBe("quiet");
      act(() => select("busy")); expect(host.textContent).toBe("busy"); expect(window.location.search).toBe("?project=busy");
    });

    it("uses the workspace default when the activity cannot be read", async () => {
      mocks.overview.mockRejectedValue(new Error("down")); await mount(); expect(host.textContent).toBe("quiet");
    });
  });

  it("shares one request between callers, forgets a failure and forgets everything after a change", async () => {
    const load = vi.fn().mockResolvedValue("first");
    const both = await Promise.all([shareRequest("key", load), shareRequest("key", load)]);
    expect(both).toEqual(["first", "first"]); expect(load).toHaveBeenCalledTimes(1);
    await shareRequest("key", load, 1000); expect(load).toHaveBeenCalledTimes(1);
    announceChange(); await shareRequest("key", load, 1000); expect(load).toHaveBeenCalledTimes(2);
    const failing = vi.fn().mockRejectedValue(new Error("no")); await expect(shareRequest("other", failing)).rejects.toThrow("no");
    await expect(shareRequest("other", failing, 1000)).rejects.toThrow("no"); expect(failing).toHaveBeenCalledTimes(2);
  });
});
