/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConfirmProvider } from "../context/ConfirmContext";
import { answersFor, changesFor, commandWords, type AppQuestion } from "../api/apps";
import { app, fakeServer, helpers, Refused, runningApp, version } from "../components/apps/fixtures/server";
import starters from "../components/apps/fixtures/starters.json";
import { button, click, render, type } from "../lib/testRender";
import { typingProblems } from "../lib/testTyping";
import { AppDetailPage, AppsPage } from "./Apps";

let current: Awaited<ReturnType<typeof render>> | null = null;
let server: ReturnType<typeof fakeServer>;
const LIST = { enabled: true, apps: [], limits: { apps: 20, memory_mb: 4096 } };
async function open(node: React.ReactNode, answers: Record<string, unknown>) {
  server = fakeServer({ "GET /api/apps/helpers": helpers(), "GET /api/ideas/starters": starters, "GET /api/settings/credentials": [], ...answers });
  vi.stubGlobal("fetch", vi.fn(server.fetcher));
  current = await render(<ConfirmProvider>{node}</ConfirmProvider>);
  await settle();
  return document.body;
}
const settle = () => click(document.body);
const list = <AppsPage projectId="p" projectName="Demo" />;
const detail = <AppDetailPage projectId="p" appId="app_1" />;
const tab = (name: string) => click([...document.querySelectorAll<HTMLElement>("[role='tab']")].find((item) => item.textContent?.startsWith(name)));
const press = async (name: string) => { await click([...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === name)); await settle(); };
const field = (label: string) => { const found = [...document.querySelectorAll("label")].find((item) => item.textContent?.startsWith(label))!; return (found.querySelector("input") ?? document.getElementById(found.htmlFor)) as HTMLInputElement; };
beforeEach(() => { window.history.replaceState({}, "", "/apps"); });
afterEach(() => { current?.unmount(); document.body.innerHTML = ""; vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("the list of apps", () => {
  it("shows state, purpose and what can be done, and starts and stops", async () => {
    const stopped = runningApp({ id: "app_2", name: "Quiz", state: "stopped", can_open: false });
    const page = await open(list, { "GET /api/apps": { ...LIST, apps: [runningApp(), stopped, app({ id: "app_3", name: "Shop" })] }, "POST /api/apps/app_2/start": stopped, "POST /api/apps/app_1/stop": stopped });
    expect(page.querySelectorAll("[aria-label='Apps'] > li")).toHaveLength(3);
    for (const text of ["Running", "Stopped", "Waits for your yes", "Customers book a time."]) expect(page.textContent).toContain(text);
    await press("Start Quiz"); await press("Stop Bookings");
    expect(server.sent("POST", "/api/apps/app_2/start")).toHaveLength(1);
    expect(server.sent("POST", "/api/apps/app_1/stop")).toHaveLength(1);
  });

  it("says what to do when it is empty, switched off, forbidden or broken", async () => {
    expect((await open(list, { "GET /api/apps": LIST })).textContent).toContain("No apps yet");
    current?.unmount(); document.body.innerHTML = "";
    const off = await open(list, { "GET /api/apps": { ...LIST, enabled: false } });
    expect(off.textContent).toContain("switched off on this server"); expect(button(off, "Add an app")).toBeUndefined();
    current?.unmount(); document.body.innerHTML = "";
    expect((await open(list, { "GET /api/apps": new Refused(403, "no") })).textContent).toContain("You may not see the apps");
    current?.unmount(); document.body.innerHTML = "";
    expect((await open(list, { "GET /api/apps": new Refused(500, "It broke.") })).textContent).toContain("It broke.");
  });

  it("adds a project from GitHub and refuses another address at its box", async () => {
    await open(list, { "GET /api/apps": LIST, "POST /api/apps": app() });
    await press("Add an app"); await tab("From GitHub");
    await type(field("Address of the project"), "https://example.com/x"); await press("Look at it");
    expect(document.body.textContent).toContain("Paste the address of a project on GitHub"); expect(document.activeElement).toBe(field("Address of the project"));
    await type(field("Address of the project"), "github.com/owner/tool.git"); await press("Look at it");
    expect(server.sent("POST", "/api/apps")).toEqual([{ name: "tool", source: { kind: "github", url: "https://github.com/owner/tool" } }]);
    expect(window.location.pathname).toBe("/apps/app_1");
  });

  it("makes an app from a starter after its questions", async () => {
    await open(list, { "GET /api/apps": LIST, "POST /api/apps": app() });
    await press("Add an app");
    await click([...document.querySelectorAll<HTMLElement>("button")].find((item) => item.querySelector("strong")?.textContent === "Form with a private list"));
    await type(field("What is it called?"), "Salon"); await press("Go on");
    expect(server.sent("POST", "/api/apps")).toMatchObject([{ name: "Salon", source: { kind: "starter", id: "collect", answers: { name: "Salon" } } }]);
  });

  it("gives the setup command of a computer once and says what a computer still needs", async () => {
    const page = await open(list, { "GET /api/apps": LIST, "GET /api/apps/helpers": helpers({ ready: false, helpers: [] }), "POST /api/apps/helpers": { name: "Attic", command: "curl -fsS https://demo/setup | sh -s -- code", code: "code", expires_at: 1 } });
    expect(page.textContent).toContain("No computer is ready to run apps");
    await type(field("Name of the computer"), "Attic"); await press("Connect a computer");
    expect(server.sent("POST", "/api/apps/helpers")).toEqual([{ name: "Attic", all_projects: false }]);
    expect(page.textContent).toContain("sh -s -- code"); expect(page.textContent).toContain("Waiting for the computer to answer");
  });
});

describe("one app", () => {
  it("shows the plan in plain words and sends exactly what was seen with the yes", async () => {
    const page = await open(detail, { "GET /api/apps/app_1": app(), "POST /api/apps/app_1/approve": app({ state: "queued", next_version: { id: "ver_1", number: 1, state: "queued" }, versions: [version({ state: "queued", can_approve: false })] }) });
    expect(page.textContent).toContain("It may reach api.example.com and nothing else.");
    await press("Yes, build and start it");
    expect(server.sent("POST", "/api/apps/app_1/approve")).toEqual([{ version_id: "ver_1", plan_sha256: "a".repeat(64), source_sha256: "b".repeat(64), commands_sha256: "", helper_id: "help_1" }]);
    expect(page.textContent).toContain("Waits its turn"); expect(button(page, "Yes, build and start it")).toBeUndefined();
  });

  it("sends the computer and the commands that were shown, and shows the new ones after a refusal", async () => {
    let seen = app({ kind: "command", versions: [version({ commands_sha256: "c".repeat(64), command_lines: ["Command count: python main.py --count"] })] });
    const page = await open(detail, { "GET /api/apps/app_1": () => seen, "POST /api/apps/app_1/approve": new Refused(409, "The app would now run on another computer than the one that was shown.") });
    expect(page.textContent).toContain("It will run on Office computer."); expect(page.textContent).toContain("python main.py --count");
    seen = app({ kind: "command", versions: [version({ runs_on: null })] });
    await press("Yes, build and start it");
    expect(page.textContent).toContain("another computer"); expect(page.textContent).not.toContain("Office computer."); expect(page.textContent).not.toContain("--count");
    await press("Yes, build and start it");
    expect(server.sent("POST", "/api/apps/app_1/approve")).toMatchObject([{ helper_id: "help_1", commands_sha256: "c".repeat(64) }, { helper_id: "", commands_sha256: "" }]);
  });

  it("asks the open questions first", async () => {
    const questions: AppQuestion[] = [
      { id: "start", field: "argv", text: "How is it started?", choices: [{ value: "0", label: "The website" }, { value: "1", label: "The tool" }] },
      { id: "secret:MAIL_KEY", field: "secrets", name: "MAIL_KEY", text: "Which stored value is MAIL_KEY?", choices: [] },
    ];
    const open_ = app({ state: "draft", versions: [version({ state: "draft", can_approve: false, questions })] });
    await open(detail, { "GET /api/apps/app_1": open_, "GET /api/settings/credentials": [{ name: "mail", kind: "token", configured: true }], "PUT /api/apps/app_1/plan": app() });
    expect(button(document.body, "Yes, build and start it")?.disabled).toBe(true);
    await type(field("How is it started?"), "1"); await type(field("Which stored value is MAIL_KEY?"), "mail"); await press("Use these answers");
    expect(server.sent("PUT", "/api/apps/app_1/plan")).toEqual([{ answers: { start: 1 } }, { changes: { secrets: [{ name: "MAIL_KEY", credential_ref: "mail" }] } }]);
    expect(button(document.body, "Yes, build and start it")?.disabled).toBe(false);
  });

  it("goes back to an earlier version after a question", async () => {
    await open(detail, { "GET /api/apps/app_1": runningApp(), "POST /api/apps/app_1/rollback": runningApp() });
    await tab("Versions"); await press("Go back to this one: version 1");
    expect(server.sent("POST", "/api/apps/app_1/rollback")).toHaveLength(0);
    await press("Go back");
    expect(server.sent("POST", "/api/apps/app_1/rollback")).toEqual([{ version_id: "ver_1" }]);
  });

  it("changes a file and keeps every letter", async () => {
    await open(detail, { "GET /api/apps/app_1": runningApp(), "GET /api/apps/app_1/files": { app_id: "app_1", version_id: "ver_2", source_sha256: "b", list: [{ path: "app.py", bytes: 5 }, { path: "logo.png", bytes: 5 }], files: { "app.py": "print" }, left_out: ["logo.png"] }, "PUT /api/apps/app_1/files": app() });
    await tab("Files"); await settle();
    expect((await typingProblems(document.querySelector("#file-text")!.parentElement!, "(1)")).problems).toEqual([]);
    await press("logo.png"); expect(document.body.textContent).toContain("cannot be shown here");
    await press("Save as a new version");
    expect(server.sent("PUT", "/api/apps/app_1/files")).toEqual([{ files: { "app.py": "print(1)" } }]);
  });

  it("saves values, secrets and limits as a new version, and keeps the cursor in all boxes", async () => {
    await open(detail, { "GET /api/apps/app_1": runningApp(), "GET /api/settings/credentials": [{ name: "mail", kind: "token", configured: true }], "PUT /api/apps/app_1/plan": runningApp() });
    await tab("Settings"); await press("Add a secret");
    const secret = [...document.querySelectorAll<HTMLElement>("fieldset")].find((item) => item.querySelector("legend")?.textContent === "Secrets")!;
    await type(secret.querySelector("input")!, "MAIL_KEY"); await type(secret.querySelector("select")!, "mail");
    await type(field("Memory"), "256"); await press("Save as a new version");
    expect(server.sent("PUT", "/api/apps/app_1/plan")).toEqual([{ changes: { environment: { MODE: "small" }, secrets: [{ name: "MAIL_KEY", credential_ref: "mail" }], hosts: ["api.example.com"], limits: { memory_mb: 256, cpu_millis: 1000, data_mb: 1024 } } }]);
    const { problems, typed } = await typingProblems(document.body, "ab"); expect(problems).toEqual([]); expect(typed).toBeGreaterThan(6);
  });

  it("warns before it deletes, and says when the data goes too", async () => {
    await open(detail, { "GET /api/apps/app_1": runningApp(), "DELETE /api/apps/app_1": { id: "app_1", deleted: true, remove_data: true, waiting_for_helper: false } });
    await tab("Settings"); await click(field("Also delete everything")); await press("Delete app");
    expect(document.body.textContent).toContain("This cannot be undone."); expect(server.sent("DELETE", "/api/apps/app_1")).toHaveLength(0);
    await press("Delete app and data");
    expect(server.sent("DELETE", "/api/apps/app_1")).toEqual([{ remove_data: true }]); expect(window.location.pathname).toBe("/apps");
  });

  it("connects a running app to lines", async () => {
    await open(detail, { "GET /api/apps/app_1": runningApp(), "POST /api/apps/app_1/connect": { integration_id: "int_1", operations: [{ id: "list", description: "Lists all bookings", approved: false }] } });
    await press("Connect it");
    expect(document.body.textContent).toContain("1 function found"); expect(document.body.textContent).toContain("Lists all bookings");
  });

  it("opens only a web address, and says why it cannot", async () => {
    const page = { close: vi.fn(), location: { replace: vi.fn() }, opener: {} as unknown };
    vi.spyOn(window, "open").mockReturnValue(page as unknown as Window);
    await open(detail, { "GET /api/apps/app_1": runningApp(), "POST /api/apps/app_1/open": { url: "javascript:alert(1)", expires_at: 1 } });
    await press("Open");
    expect(page.close).toHaveBeenCalled(); expect(page.location.replace).not.toHaveBeenCalled(); expect(document.body.textContent).toContain("cannot be opened");
  });
});

it("puts each answer where the server expects it", () => {
  const question = (id: string, field_: string, more: Partial<AppQuestion> = {}): AppQuestion => ({ id, field: field_, text: "", choices: [], ...more });
  const asked = { plan: version().plan, draft: {}, questions: [question("port", "port"), question("argv", "argv"), question("hosts", "hosts", { several: true }), question("setting:SIZE", "environment", { name: "SIZE" }), question("functions", "functions", { several: true })] };
  const values = { port: "8080", argv: 'python main.py "my file"', hosts: ["b.example.com"], "setting:SIZE": "9", functions: ["a.run"] };
  expect(answersFor(asked, values)).toEqual({ port: 8080, functions: ["a.run"] });
  expect(changesFor(asked, values)).toEqual({ argv: ["python", "main.py", "my file"], hosts: ["api.example.com", "b.example.com"], environment: { MODE: "small", SIZE: "9" } });
  expect(commandWords("  ")).toEqual([]);
});
