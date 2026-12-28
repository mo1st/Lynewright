/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider } from "../ui";

const mocks = vi.hoisted(() => ({ tenants: vi.fn(), request: vi.fn() }));
vi.mock("../../context/ProjectContext", () => ({ useProject: () => ({ projects: [{ project_id: "p1", name: "Demo" }, { project_id: "p2", name: "Project B" }] }) }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), api: { tenants: mocks.tenants }, apiRequest: mocks.request, getActiveTenantId: () => "t1" }));
const { ProjectsPanel } = await import("./ProjectsPanel");

describe("ProjectsPanel", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div"); document.body.appendChild(host); root = createRoot(host);
    mocks.tenants.mockReset().mockResolvedValue([{ id: "t1", default_project_id: "p1", preferred_project_id: null }]); mocks.request.mockReset();
  });
  afterEach(() => { act(() => root.unmount()); document.body.innerHTML = ""; });
  const show = async () => { await act(async () => { root.render(<ToastProvider><ProjectsPanel /></ToastProvider>); }); };
  async function choose(value: string) {
    const select = host.querySelector("select")!;
    await act(async () => { select.value = value; select.dispatchEvent(new Event("change", { bubbles: true })); });
    await act(async () => { host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
  }

  it("shows the project in use and saves a choice", async () => {
    mocks.request.mockResolvedValue({ default_project_id: "p2", preferred_project_id: "p2" });
    await show();
    expect(host.textContent).toContain("In use now: Demo (the oldest project)");
    await choose("p2");
    expect(mocks.request).toHaveBeenCalledWith("/api/tenants/t1/default-project", expect.objectContaining({ method: "PUT", body: '{"project_id":"p2"}' }));
    expect(host.textContent).toContain("In use now: Project B");
  });

  it("shows the server's message when saving fails", async () => {
    mocks.request.mockRejectedValue(new Error("That project was not found or is archived."));
    await show(); await choose("p2");
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("archived");
    expect(host.querySelector("select")!.value).toBe("p2");
  });
});
