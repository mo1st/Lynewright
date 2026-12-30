/** @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Starter } from "../../api/ideas";
import { button, click, render, type } from "../../lib/testRender";
import { typingProblems } from "../../lib/testTyping";
import starters from "./fixtures/starters.json";
import QuestionForm from "./QuestionForm";

const ALL = [...starters.starters, ...starters.lines] as unknown as Starter[];
let current: Awaited<ReturnType<typeof render>> | null = null;
const onSubmit = vi.fn();
const starter = (id: string) => ALL.find((item) => item.id === id)!;
const show = async (questions: Starter["questions"]) => { current = await render(<QuestionForm questions={questions} submitLabel="Make it" busy={false} onSubmit={onSubmit} />); return current.host; };
const field = (host: ParentNode, label: string, nth = 0) => {
  const found = [...host.querySelectorAll("label")].filter((item) => item.textContent?.startsWith(label))[nth];
  if (!found) throw new Error(`No “${label}”`);
  return (found.querySelector("input") ?? document.getElementById(found.htmlFor)) as HTMLInputElement;
};
afterEach(() => { current?.unmount(); document.body.innerHTML = ""; vi.clearAllMocks(); });

describe("questions as a form", () => {
  it("sends only what a person changed, so the server keeps its defaults", async () => {
    const host = await show(starter("collect").questions);
    await type(field(host, "What is it called?"), "Hair salon");
    await click(button(host, "Make it"));
    expect(onSubmit).toHaveBeenCalledWith({ name: "Hair salon" });
  });

  it("makes a table, numbers, choices and ticks from clicks and typing", async () => {
    const host = await show(starter("calculator").questions);
    await type(field(host, "What is it called?"), "Paint");
    await click(button(host, "Make it"));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(host.textContent).toContain("Add at least one.");
    await type(field(host, "Field"), "Length");
    await type(field(host, "Unit"), "m");
    await type(field(host, "Smallest value"), "much");
    await type(field(host, "Result"), "Area");
    await type(field(host, "Formula"), "Length * 2");
    await click(button(host, "Make it"));
    expect(host.textContent).toContain("Write a number, for example 5.");
    expect(document.activeElement).toBe(field(host, "Smallest value"));
    await type(field(host, "Smallest value"), "1,5");
    await click(button(host, "Make it"));
    expect(onSubmit).toHaveBeenCalledWith({ name: "Paint", fields: [{ label: "Length", type: "number", unit: "m", min: 1.5 }], results: [{ label: "Area", formula: "Length * 2" }] });
  });

  it("asks some questions only after a fitting answer", async () => {
    const host = await show(starter("quiz").questions);
    expect(host.textContent).not.toContain("May people see what others answered");
    await type(field(host, "What should it be?"), "survey");
    expect(host.textContent).toContain("May people see what others answered");
    expect(host.textContent).not.toContain("Text for a very good result");
  });

  it("shows the short questions of an idea too", async () => {
    const host = await show([{ id: "hours", text: "Between which hours?", example: "9 to 17" }]);
    expect(field(host, "Between which hours?").placeholder).toBe("For example 9 to 17");
    await type(field(host, "Between which hours?"), " 8 to 12 ");
    await click(button(host, "Make it"));
    expect(onSubmit).toHaveBeenCalledWith({ hours: "8 to 12" });
  });

  it("keeps the cursor and every letter in all boxes of all starters", async () => {
    for (const item of ALL) {
      const host = await show(item.questions);
      host.querySelectorAll("details").forEach((part) => { part.open = true; });
      const { problems, typed } = await typingProblems(host, "ab");
      expect(problems, item.id).toEqual([]);
      expect(typed, item.id).toBeGreaterThan(1);
      current?.unmount(); document.body.innerHTML = "";
    }
  }, 60_000);
});
