/** @vitest-environment jsdom */
import { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Idea } from "../api/ideas";
import { fakeServer, Refused } from "../components/apps/fixtures/server";
import starters from "../components/apps/fixtures/starters.json";
import { click, render, type } from "../lib/testRender";
import { typingProblems } from "../lib/testTyping";
import Start from "./Start";

let current: Awaited<ReturnType<typeof render>> | null = null;
let server: ReturnType<typeof fakeServer>;
const AI = { tasks: [{ task_type: "text", provider: "demo", model: "m", enabled: true, key_configured: true, will_use_fallback: false }] };
const idea = (change: Partial<Idea> = {}): Idea => ({ id: "idea_1", state: "proposal", title: "Booking page", summary: ["A page where customers choose a day and a time.", "A list of all bookings for you."], questions: [], makes: [{ kind: "app", name: "Bookings", id: "app_1" }], needs: [{ text: "An address of your mail service", where: "/settings/credentials" }], checks: [{ text: "The page opens", passed: null }], next: "approve", text: "I want customers to book a time.", reach: [], events: [], created_at: 1, updated_at: 1, progress: "", error: "", origin: "the ready-made 'Form with a private list' with your answers", can_accept: true, proposal_sha256: "c".repeat(64), source_sha256: "d".repeat(64), run_id: "", assistant_text: "Use Lynewright for this.", ...change });
async function open(answers: Record<string, unknown>, ideaId = "") {
  server = fakeServer({ "GET /api/ideas/starters": starters, "GET /api/ai/readiness": AI, "GET /api/ideas": { items: [] }, ...answers });
  vi.stubGlobal("fetch", vi.fn(server.fetcher));
  current = await render(<Start projectId="p" ideaId={ideaId} />);
  await click(document.body);
  return current.host;
}
const press = async (name: string) => { await click([...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === name)); await click(document.body); };
const field = (label: string) => document.getElementById([...document.querySelectorAll("label")].find((item) => item.textContent?.startsWith(label))!.htmlFor) as HTMLTextAreaElement;
beforeEach(() => { window.history.replaceState({}, "", "/start"); });
afterEach(() => { current?.unmount(); document.body.innerHTML = ""; vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("start from an idea", () => {
  it("takes an example or own words, and keeps the words when sending fails", async () => {
    let fail = true;
    const host = await open({ "POST /api/ideas": () => fail ? new Refused(503, "Busy. Try again in a minute.") : idea() });
    await press("Show me a proposal"); expect(host.textContent).toContain("Write in one sentence"); expect(server.sent("POST", "/api/ideas")).toEqual([]);
    await press("A quiz about my city that people can play on their phone.");
    await press("Show me a proposal"); expect(host.textContent).toContain("Busy."); expect(field("What do you want to have?").value).toContain("A quiz about my city");
    fail = false; await press("Show me a proposal");
    expect(server.sent("POST", "/api/ideas")[1]).toEqual({ text: "A quiz about my city that people can play on their phone." });
    expect(window.location.pathname + window.location.search).toBe("/start?item=idea_1");
  });

  it("offers ready-made apps and a text for an assistant without an AI", async () => {
    const host = await open({ "GET /api/ai/readiness": { tasks: [] }, "POST /api/ideas": idea() });
    expect(host.textContent).toContain("No AI is connected here"); expect(host.querySelector("details")?.open).toBe(true); expect(host.textContent).toContain("ideas.start");
    await click([...host.querySelectorAll<HTMLElement>("button")].find((item) => item.querySelector("strong")?.textContent === "Website"));
    await type(field("What is it called?"), "Bakery"); await type(field("What is it about"), "Fresh bread."); await press("Go on");
    expect(server.sent("POST", "/api/ideas")).toEqual([{ text: "Website", starter: "website", answers: { name: "Bakery", intro: "Fresh bread." } }]);
    expect(window.location.search).toBe("?item=idea_1");
  });

  it("asks, proposes, builds and is ready", async () => {
    const host = await open({
      "GET /api/ideas/idea_1": idea({ state: "questions", questions: [{ id: "hours", text: "Between which hours?", example: "9 to 17" }], next: "answer" }),
      "POST /api/ideas/idea_1/answer": idea(), "POST /api/ideas/idea_1/accept": idea({ state: "building" }),
    }, "idea_1");
    expect(host.querySelector("h2")?.textContent).toBe("A few questions");
    await type(field("Between which hours?"), "9 to 17"); await press("Go on");
    expect(server.sent("POST", "/api/ideas/idea_1/answer")).toEqual([{ answers: { hours: "9 to 17" } }]);
    expect(host.textContent).toContain("A list of all bookings for you."); expect(host.querySelector("a[href='/settings/credentials']")).not.toBeNull();
    await press("Yes, make it"); expect(host.textContent).toContain("It is being made");
    expect(server.sent("POST", "/api/ideas/idea_1/accept")).toEqual([{ proposal_sha256: "c".repeat(64), source_sha256: "d".repeat(64) }]);
  });

  it("asks for a yes only when nothing is missing, and shows ideas to go on with", async () => {
    let host = await open({ "GET /api/ideas/idea_1": idea({ can_accept: false, needs: [{ text: "Connect a computer that can run apps.", where: "/apps" }] }) }, "idea_1");
    expect([...host.querySelectorAll("button")].find((item) => item.textContent === "Yes, make it")?.disabled).toBe(true); expect(host.querySelector("main a[href='/apps'], a[href='/apps']")).not.toBeNull();
    current?.unmount(); document.body.innerHTML = "";
    host = await open({ "GET /api/ideas": { items: [idea()] } });
    expect(host.textContent).toContain("Waits for your yes"); await press("Show Booking page");
    expect(window.location.search).toBe("?item=idea_1");
  });

  it("takes another ready-made one without answers to the old questions", async () => {
    const questions = [{ id: "name", text: "What is it called?", type: "text", required: true }, { id: "starter", text: "Take another ready-made one", type: "choice", more: true, default: "collect", choices: [{ id: "collect", text: "Form" }, { id: "quiz", text: "Quiz" }] }];
    await open({ "GET /api/ideas/idea_1": idea({ state: "questions", questions }), "POST /api/ideas/idea_1/answer": idea() }, "idea_1");
    await type(field("Take another ready-made one"), "quiz"); await press("Go on");
    expect(server.sent("POST", "/api/ideas/idea_1/answer")).toEqual([{ answers: { starter: "quiz" } }]);
  });

  it("looks again while it is being made", async () => {
    let state: Idea["state"] = "building";
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const host = await open({ "GET /api/ideas/idea_1": () => idea({ state, checks: [{ text: "The page opens", passed: state === "ready" }], next: "open" }) }, "idea_1");
    expect(host.textContent).toContain("not checked yet");
    state = "ready";
    await act(async () => { vi.advanceTimersByTime(3100); await new Promise((resolve) => setTimeout(resolve, 5)); });
    expect(host.textContent).toContain("It is ready"); expect(host.textContent).toContain("The page opens: works");
  });

  it("shows a proposal again that changed after the person looked at it, and says yes only to that one", async () => {
    const old = "a".repeat(64); const fresh = "b".repeat(64);
    let now = idea({ can_accept: true, needs: [], proposal_sha256: old });
    const host = await open({ "GET /api/ideas/idea_1": () => now, "POST /api/ideas/idea_1/accept": () => now.proposal_sha256 === fresh && server.sent("POST", "/api/ideas/idea_1/accept").length > 1 ? idea({ state: "building" }) : new Refused(409, "The proposal changed since you looked at it. Look at it again.") }, "idea_1");
    now = idea({ can_accept: true, needs: [], proposal_sha256: fresh, summary: ["A page with a phone number."] });
    await press("Yes, make it");
    expect(host.textContent).toContain("The proposal changed since you looked at it."); expect(host.textContent).toContain("A page with a phone number.");
    expect(document.activeElement?.id).toBe("idea-step");
    await press("Yes, make it");
    expect(server.sent("POST", "/api/ideas/idea_1/accept")).toEqual([{ proposal_sha256: old, source_sha256: "d".repeat(64) }, { proposal_sha256: fresh, source_sha256: "d".repeat(64) }]);
    expect(host.textContent).toContain("It is being made"); expect(host.textContent).not.toContain("The proposal changed");
  });

  it("says clearly that a repaired program needs a new yes", async () => {
    const note = "The first try did not work (The page did not open). The program was repaired. It is not the same as before, so it needs your yes again.";
    const accepted = [{ at: 1, text: "A proposal was made.", by: "user:u" }, { at: 2, text: "Accepted.", by: "user:u" }];
    let now = idea({ state: "building", events: accepted });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const host = await open({ "GET /api/ideas/idea_1": () => now }, "idea_1");
    now = idea({ can_accept: true, needs: [], yes_again: note, summary: [note, "A page to book."], events: [...accepted, { at: 3, text: "It did not work: The page did not open" }, { at: 4, text: "A proposal was made." }] });
    await act(async () => { vi.advanceTimersByTime(3100); await new Promise((resolve) => setTimeout(resolve, 5)); });
    expect(host.querySelector("#idea-step")?.textContent).toBe("It needs your yes again");
    expect(host.textContent!.split(note)).toHaveLength(2); // Once, in the notice, and not again in the list.
    expect([...host.querySelectorAll("li")].some((item) => item.textContent === "A page to book.")).toBe(true);
  });

  it("does not ask again when the person changed the proposal after the yes", async () => {
    const host = await open({ "GET /api/ideas/idea_1": idea({ events: [{ at: 1, text: "Accepted.", by: "user:u" }, { at: 2, text: "A proposal was made.", by: "user:u" }] }) }, "idea_1");
    expect(host.querySelector("#idea-step")?.textContent).toBe("This is what you would get");
  });

  it("changes it in own words", async () => {
    await open({ "GET /api/ideas/idea_1": idea({ state: "failed", error: "The page did not open." }), "POST /api/ideas/idea_1/change": idea() }, "idea_1");
    expect(document.body.textContent).toContain("The page did not open.");
    await type(field("What should be different?"), "Make it green"); await press("Change it like this");
    expect(server.sent("POST", "/api/ideas/idea_1/change")).toEqual([{ text: "Make it green" }]);
  });

  it("never shows JSON, and keeps the cursor while typing", async () => {
    const host = await open({});
    const own = host.cloneNode(true) as HTMLElement;
    own.querySelectorAll("section li").forEach((card) => card.remove()); // The words of the starters are not ours.
    expect(own.textContent).not.toMatch(/json|yaml|docker|container|api\b/i);
    expect((await typingProblems(host, "I want")).problems).toEqual([]);
  });
});
