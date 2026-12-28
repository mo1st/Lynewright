import { afterEach, describe, expect, it, vi } from "vitest";
import { attentionApi } from "../api/attentionClient";
import { answerPath, asksYou, sortLines, startedByText } from "./attention";
import { lineRow, waitingItem } from "./attentionFixtures";
import { statusLabel, statusTone, stepKindLabel } from "./status";

describe("words for people", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("reports an answer it cannot use instead of handing it to every page", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response('{"items":[]}', { status: 200, headers: { "content-type": "application/json" } })));
    await expect(attentionApi.overview()).rejects.toThrow("could not be read"); await expect(attentionApi.run("run-1")).rejects.toThrow("could not be read");
  });
  it("turns stored statuses and step kinds into words", () => {
    expect([statusLabel("done_with_errors"), statusLabel("failed"), statusLabel("held"), statusLabel("off"), statusLabel("something_new"), statusLabel("")]).toEqual(["Partly done", "Failed", "On hold", "Switched off", "Something new", "—"]);
    expect([stepKindLabel("gate:review"), stepKindLabel("async_operation"), stepKindLabel("unknown_kind")]).toEqual(["Your review", "Automatic step", "Step"]);
    expect(statusTone("waiting")).toBe("attention");
  });
  it("names who started a run and never shows an id", () => {
    expect([startedByText({ kind: "person", name: "You" }), startedByText({ kind: "automation", name: "Every morning" }), startedByText({ kind: "assistant", name: "" }), startedByText({ kind: "person", name: "" }), startedByText({ kind: "system", name: "" })])
      .toEqual(["You", "Every morning", "An assistant", "A former user", "Lynewright"]);
  });
  it("puts lines that need a person first and counts 2 before 10", () => {
    const names = sortLines([lineRow({ name: "Line 10" }), lineRow({ name: "Line 2" }), lineRow({ name: "Off", state: "off" }), lineRow({ name: "Z", state: "failed" }), lineRow({ name: "Y", state: "waiting" })]).map((line) => line.name);
    expect(names).toEqual(["Y", "Z", "Line 2", "Line 10", "Off"]);
  });
  it("sends each question to the place where it is answered", () => {
    expect(answerPath(waitingItem({ answer_in: "telegram" }))).toBe("/reviews?item=run-waiting");
    expect(answerPath(waitingItem({ kind: "operator", id: "a1", project_id: "p 1" }))).toBe("/reviews?area=operator&project=p%201");
    const outside = waitingItem({ kind: "input", answer_in: "run" }); expect(answerPath(outside)).toBe("/runs/run-waiting?project=project-1"); expect(asksYou(outside)).toBe(false);
  });
});
