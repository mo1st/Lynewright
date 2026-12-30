/** @vitest-environment jsdom */
// Every kind of step is made here the way a person makes it: with clicks and typing, without JSON.
import { readFileSync } from "node:fs";
import { act, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { click, render, type } from "../../../lib/testRender";
import { typingProblems } from "../../../lib/testTyping";
import demoLines from "./fixtures/demoLines.json";
import LineEditor from "./LineEditor";
import { applyMap } from "./mapPreview";
import { findProblems, serverProblem } from "./checks";
import type { Definition, Draft } from "./model";
import { NO_SAMPLES, questionAbout, type Samples } from "./values";

const operation = (contract: string, name: string, properties: Record<string, Record<string, unknown>>, required: string[] = [], extra: Partial<ProductionOperation> = {}): ProductionOperation => ({
  operation_id: `${contract}.${name}`, kind: "native", contract, operation: name, description: `Does ${name}.`, schema: { type: "object", properties, required, additionalProperties: false }, ...extra,
});
const PAGE = { type: "object", properties: { url: { type: "string" }, score: { type: "number" }, slow: { type: "boolean" } } };
const OPERATIONS = [
  operation("web", "list_pages", { site: { type: "string", title: "Site" }, limit: { type: "integer" }, deep: { type: "boolean" }, order: { type: "string", enum: ["new", "old"] } }, ["site"], { output_schema: { type: "object", properties: { pages: { type: "array", items: PAGE }, title: { type: "string" }, shot: { type: "object", properties: { media_id: { type: "string" } } } } } }),
  operation("web", "check_page", { url: { type: "string" } }, ["url"], { output_schema: PAGE }),
  operation("mail", "send", { to: { type: "array", items: { type: "string" } }, options: { type: "object", properties: { from: { type: "string" }, copies: { type: "integer" } } }, file: { type: "string", format: "lynewright-media" }, headers: { type: "object", additionalProperties: { type: "string" } }, extra: {} }, ["to"]),
  operation("film", "render", { title: { type: "string" } }, ["title"], { async: { status_operation: "status" } }),
  operation("film", "start", { title: { type: "string" } }, ["title"]),
  operation("film", "status", { job_id: { type: "string" } }, ["job_id"]),
  operation("program", "run_check", Object.fromEntries([
    ...["path", "query", "headers"].map((name) => [name, { type: "object", properties: {}, required: [], additionalProperties: false }]),
    ["body", { type: "object", properties: { style: { type: "string", enum: ["short", "long"] }, page: { type: "string", format: "lynewright-upload" }, page_2: { type: "string", format: "lynewright-upload" }, strict: { type: "boolean" }, depth: { type: "integer" }, limit: { type: "integer" } } }],
  ])),
  operation("ai", "generate_json", { instructions: { type: "string" }, schema: { type: "object" } }, ["instructions", "schema"]),
];

let current: { host: HTMLElement; unmount: () => void } | null = null;
let draft: Draft;
const onSave = vi.fn();
const onDraft = vi.fn();
const empty = (): Draft => ({ id: "", name: "", project_id: "p", enabled: true, definition: { stages: [] } });

function Harness({ start, samples, serverError }: { start: Draft; samples?: Samples; serverError?: string }) {
  const [value, setValue] = useState(start);
  draft = value;
  return <LineEditor draft={value} isNew={!start.id} operations={OPERATIONS} samples={samples} busy={false} serverError={serverError} onDraftChange={(next) => { onDraft(next); setValue(next); }} onSave={onSave} onClose={() => undefined} />;
}
async function open(definition: Definition = { stages: [] }, samples: Samples = NO_SAMPLES, serverError = "") {
  current = await render(<Harness start={definition.stages.length ? { ...empty(), id: "demo", name: "Demo", definition } : empty()} samples={samples} serverError={serverError} />);
}
afterEach(() => { current?.unmount(); document.body.innerHTML = ""; current = null; vi.clearAllMocks(); });

const host = () => current!.host;
const card = (step: number) => host().querySelector<HTMLElement>(`[data-step="${step}"]`)!;
/** The words a screen reader gives a control: its aria-label, or its label. */
const nameOf = (element: Element, labels: Map<string, string>) => (element.getAttribute("aria-label") ?? (labels.get(element.id) || element.closest("label")?.textContent || element.textContent) ?? "").trim();
/** Read once: asking every element for its own labels takes jsdom many seconds. */
const labelsNow = () => new Map([...document.querySelectorAll("label")].filter((label) => label.htmlFor).map((label) => [label.htmlFor, label.textContent ?? ""]));
function control<T extends HTMLElement = HTMLInputElement>(scope: ParentNode, name: string, selector = "input, select, textarea"): T {
  const labels = labelsNow();
  const all = [...scope.querySelectorAll<T>(selector)];
  const found = all.find((item) => nameOf(item, labels) === name) ?? all.find((item) => nameOf(item, labels).startsWith(name));
  if (!found) throw new Error(`There is no “${name}”. There are: ${all.map((item) => nameOf(item, labels)).join(" | ")}`);
  return found;
}
const press = (scope: ParentNode, name: string) => click(control<HTMLButtonElement>(scope, name, "button"));
const fill = (scope: ParentNode, name: string, value: string) => type(control(scope, name) as HTMLInputElement, value);
const tick = (scope: ParentNode, name: string) => click(control(scope, name));
/** Take a value from the open picker. */
async function pick(group: string, value: string) {
  const dialog = host().querySelector<HTMLElement>("[role='dialog']")!;
  const section = [...dialog.querySelectorAll("section")].find((item) => item.getAttribute("aria-label")?.startsWith(group))!;
  await click([...section.querySelectorAll("button")].find((item) => item.querySelector("strong")?.textContent === value));
}
async function addStep(name: string) {
  await press(host(), "Add a step");
  await click([...host().querySelectorAll<HTMLElement>("[role='dialog'] button")].find((item) => item.querySelector("strong")?.textContent === name));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 5)); });
}
async function newVar(scope: ParentNode, opener: string, name: string) {
  await press(scope, opener);
  const dialog = host().querySelector<HTMLElement>("[role='dialog']")!;
  await fill(dialog, "Name of a new start value", name);
  await press(dialog, "Add");
}
const tool = (contract: string, name: string) => ({ operation_id: `${contract}.${name}`, contract, operation: name });
const list: Definition["stages"][number] = { id: "list", kind: "operation", ...tool("web", "list_pages"), args_template: { site: "{{run.vars.site}}" } };

describe("each kind of step, made only by clicks and typing", () => {
  it("Call a tool: text with an inserted value, a number, yes or no and a choice", async () => {
    await open();
    await fill(host(), "Name", "Weekly check");
    expect(draft.id).toBe("weekly-check");
    await addStep("Call a tool");
    await fill(card(1), "Step name", "List pages");
    await fill(card(1), "Tool", "web.list_pages");
    await newVar(card(1), "Insert a value into Site", "site");
    await fill(card(1), "Limit", "5");
    await fill(card(1), "Deep", "true");
    await fill(card(1), "Order", "0");
    expect(draft.definition).toEqual({ stages: [{ id: "list-pages", kind: "operation", label: "List pages", ...tool("web", "list_pages"), args_template: { site: "{{run.vars.site}}", limit: 5, deep: true, order: "new" } }] });
    await press(host(), "Save line");
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("Call a tool: a program shows its own options, not the parts of a web request", async () => {
    await open();
    await addStep("Call a tool");
    await fill(card(1), "Tool", "program.run_check");
    const labels = [...card(1).querySelectorAll("legend, label")].map((item) => item.textContent);
    for (const part of ["Path", "Query", "Headers", "Body"]) expect(labels).not.toContain(part);
    expect([...card(1).querySelectorAll("summary")].map((item) => item.textContent)).toContain("5 more inputs you may set");
    await fill(card(1), "Style", "1");
    await fill(card(1), "Depth", "3");
    expect(draft.definition.stages[0].args_template).toEqual({ body: { style: "long", depth: 3 } });
  });
  it("Call a tool: lists, groups, named values, a file and a value nobody describes", async () => {
    await open({ stages: [list] });
    await addStep("Call a tool");
    await fill(card(2), "Tool", "mail.send");
    await press(card(2), "Add one to To");
    await fill(card(2), "To 1", "team");
    await press(card(2), "Add another to To");
    await press(card(2), "Insert a value into To 2");
    await pick("Start values", "site");
    await fill(card(2), "From", "me");
    await fill(card(2), "Copies", "2");
    await press(card(2), "File: choose");
    await pick("Step 1", "shot");
    await press(card(2), "Add a value to Headers");
    await fill(card(2), "Name of Headers 1", "X-Kind");
    await fill(card(2), "Value of X Kind", "report");
    await fill(card(2), "Kind of value for Extra", "boolean");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "operation", ...tool("mail", "send"),
      args_template: { to: ["team", "{{run.vars.site}}"], options: { from: "me", copies: 2 }, file: "{{stages.list.output.shot}}", headers: { "X-Kind": "report" }, extra: true } });
  });

  it("Call a tool: says what an AI answer must contain without a schema", async () => {
    await open({ stages: [list] });
    await addStep("Call a tool");
    await fill(card(2), "Tool", "ai.generate_json");
    await fill(card(2), "Instructions", "Write a report.");
    await press(card(2), "Add a part to the answer");
    await fill(card(2), "Name of part 1 of the answer", "title");
    await press(card(2), "Add a part to the answer");
    await fill(card(2), "Name of part 2 of the answer", "points");
    await fill(card(2), "Kind of points", "texts");
    expect(draft.definition.stages[1].args_template).toEqual({ instructions: "Write a report.", schema: { type: "object", properties: { title: { type: "string" }, points: { type: "array", items: { type: "string" } } }, required: ["title", "points"], additionalProperties: false } });
    // The next step can already use the parts of the answer.
    await addStep("Send a message");
    await press(card(3), "Insert a value into Message");
    await pick("Step 2", "document › title");
    expect(draft.definition.stages[2].message_template).toBe("{{stages.step-2.output.document.title}}");
  });

  it("Start a long job: by itself when the tool says so, and with a second tool when not", async () => {
    await open({ stages: [list] });
    await addStep("Call a tool");
    await fill(card(2), "Tool", "film.render");
    await fill(card(2), "Title", "Film");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "async_operation", ...tool("film", "render"), args_template: { title: "Film" } });
    await addStep("Start a long job");
    await fill(card(3), "Tool", "film.start");
    await fill(card(3), "Title", "Film");
    await fill(card(3), "What it does", "async_operation");
    await fill(card(3), "Tool that answers how far", "film.status");
    await fill(card(3), "Where the first answer", "job_id");
    expect(draft.definition.stages[2]).toEqual({ id: "step-3", kind: "async_operation", ...tool("film", "start"), args_template: { title: "Film" },
      status_operation: tool("film", "status"), async_ref_path: "job_id", status_ref_field: "job_id", status_args_template: { job_id: "{{stages.step-3.output.job_id}}" } });
  });

  it("Do it for every item", async () => {
    await open({ stages: [list] });
    await addStep("Do it for every item");
    await press(card(2), "The list: choose");
    await pick("Step 1", "pages");
    await fill(card(2), "Tool", "web.check_page");
    await press(card(2), "Insert a value into Url");
    await pick("The item", "url");
    await fill(card(2), "How many at once", "3");
    await fill(card(2), "The most items", "50");
    await fill(card(2), "When one item fails", "ignore");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "for_each", items: "{{stages.list.output.pages}}", ...tool("web", "check_page"), input: { url: "{{item.url}}" }, on_item_error: "ignore", concurrency: 3, max_items: 50 });
  });

  it("Sort and filter a list, with a preview from the last run", async () => {
    await open({ stages: [list] }, { vars: {}, stages: { list: { output: { pages: [{ url: "a", score: 9, slow: false }, { url: "b", score: 40, slow: true }, { url: "c", score: 70, slow: true }] } } } });
    await addStep("Sort and filter a list");
    await press(card(2), "The list: choose");
    await pick("Step 1", "pages");
    await press(card(2), "Take over all 3 fields");
    await press(card(2), "Remove slow");
    await press(card(2), "Add a field");
    await fill(card(2), "Name of field 3", "from");
    await press(card(2), "Use a fixed value for from");
    await fill(card(2), "Fixed value of from", "web");
    await tick(card(2), "Keep only some items");
    await fill(card(2), "Field to compare", "score");
    await fill(card(2), "Comparison", ">");
    await fill(card(2), "Compare with", "20");
    await fill(card(2), "Sort by", "score");
    await fill(card(2), "Order", "desc");
    await fill(card(2), "Keep at most", "10");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "map", items: "{{stages.list.output.pages}}", fields: { url: "{{item.url}}", score: "{{item.score}}", from: "web" }, where: { path: "score", op: ">", value: 20 }, sort: { order: "desc", path: "score" }, limit: 10 });
    const preview = card(2).querySelector("[aria-label='Preview with the last run']")!;
    expect(preview.textContent).toContain("3 in, 2 out");
    expect([...preview.querySelectorAll("tbody tr")].map((row) => row.textContent)).toEqual(["c70web", "b40web"]);
  });

  it("Go on only if", async () => {
    await open({ stages: [list] });
    await addStep("Go on only if");
    await press(card(2), "Look at: choose");
    await pick("Step 1", "pages");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "condition", when: { path: "stages.list.output.pages", truthy: true, action: "stop" } });
    await fill(card(2), "Go on if it", "equals");
    await fill(card(2), "This value", "ready");
    await fill(card(2), "Otherwise", "skip");
    expect(draft.definition.stages[1].when).toEqual({ path: "stages.list.output.pages", action: "skip", equals: "ready" });
  });

  it("Ask a person: shows the files of a job, and says so when nothing would be shown", async () => {
    const job = operation("shop", "make", {}, [], { output_schema: { type: "object", properties: { job_id: { type: "string" } } }, integration_id: "shop", async: { status_operation_id: "state" } });
    const state = operation("shop", "state", {}, [], { operation_id: "lynewright.operation.7", integration_id: "shop", output_schema: { type: "object", properties: { job_id: { type: "string" }, status: { type: "string" }, artifacts: { type: "array", items: { type: "object" } } } } });
    const files = questionAbout([{ id: "make", kind: "async_operation", contract: job.contract, operation: job.operation, operation_id: job.operation_id }], [job, state]);
    expect(files).toEqual({ label: "Is this right?", media_refs: "{{stages.make.output.artifacts}}" });
    const empty = { name: "A", id: "a", definition: { stages: [list, { id: "ask", kind: "gate:review", items_template: [{ label: "" }] }] } } as Parameters<typeof findProblems>[0];
    expect(findProblems(empty, OPERATIONS).map((problem) => problem.message)).toContain("The person would see nothing. Write a title, or choose the result to show.");
  });

  it("Ask a person: own entry with a file, make it again, reminder and end", async () => {
    await open({ stages: [list] });
    await addStep("Ask a person");
    // It shows the result of the step before it, without a click.
    expect(draft.definition.stages[1].items_template).toEqual([{ label: "Is this right?", text: "{{stages.list.output.title}}" }]);
    await fill(card(2), "Title of entry 1", "");
    await press(card(2), "Insert a value into Title");
    await pick("Step 1", "title");
    await fill(card(2), "Text of entry 1", "Is this right?");
    await press(card(2), "Picture or file: choose");
    await pick("Step 1", "shot › media id");
    await fill(card(2), "After a no", "redo");
    await fill(card(2), "Start again from", "list");
    await fill(card(2), "How many times at most", "2");
    await fill(card(2), "The person may change the text", "yes");
    await fill(card(2), "Remind after", "2");
    await fill(card(2), "Give up after", "3");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "gate:review", items_template: [{ label: "{{stages.list.output.title}}", text: "Is this right?", media_id: "{{stages.list.output.shot.media_id}}" }],
      on_reject: "redo", redo_stage: "list", max_redo_rounds: 2, review_edit: { editable: true }, remind_after_seconds: 7200, expires_after_seconds: 259200 });
  });

  it("Ask a person about every item of a list", async () => {
    await open({ stages: [list] });
    await addStep("Ask a person");
    await fill(card(2), "What the person sees", "list");
    await press(card(2), "The list to show: choose");
    await pick("Step 1", "pages");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "gate:review", items_template: "{{stages.list.output.pages}}" });
    expect(card(2).textContent).toContain("Asks a person about every item of “pages” from step 1, List.");
  });

  it("Let a person choose: own options, or a list with extra buttons", async () => {
    await open({ stages: [list] });
    await addStep("Let a person choose");
    await fill(card(2), "Title of option 1", "Red");
    await fill(card(2), "Title of option 2", "Blue");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "gate:choice", options_template: [{ label: "Red" }, { label: "Blue" }] });
    await fill(card(2), "The options", "list");
    await press(card(2), "The list with the options: choose");
    await pick("Step 1", "pages");
    await fill(card(2), "Show at most", "4");
    await tick(card(2), "“New options”");
    await tick(card(2), "“Drop”");
    await fill(card(2), "Remember of a dropped option", "url, score");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "gate:choice", options_template: "{{stages.list.output.pages}}", options_limit: 4, regenerate: { rerun_from: "list" }, drop: { keep_fields: ["url", "score"] } });
  });

  it("Send a message, and the settings for tries, time and repair", async () => {
    await open({ stages: [list] });
    await addStep("Send a message");
    await fill(card(2), "Title", "Done");
    await fill(card(2), "Message", "All pages are checked.");
    expect(draft.definition.stages[1]).toEqual({ id: "step-2", kind: "notify", title: "Done", message_template: "All pages are checked." });
    await fill(card(1), "Seconds for one call", "90");
    await fill(card(1), "Try again after a failure", "2");
    await fill(card(1), "Wait for the job at most", "1,5");
    await tick(card(1), "Use the earlier result again");
    await tick(card(1), "Repair it by itself");
    await fill(card(1), "Note for the steps", "Shorter.");
    expect(draft.definition.stages[0]).toEqual({ ...list, timeout_seconds: 90, auto_retry: 2, max_wait_seconds: 5400, reuse_unchanged: true, on_content_failure: { rerun_from: "list", max: 1, note: "Shorter." } });
  });
});

describe("an existing definition", () => {
  const text = readFileSync("../docs/examples.md", "utf8").replace(/\r\n/g, "\n");
  const examples = [...text.matchAll(/^## ([^\n]+)\n(?:(?!^## )[\s\S])*?```json\n([\s\S]*?)\n```/gm)].map((match) => [match[1], JSON.parse(match[2]) as Definition] as const).filter(([, definition]) => Array.isArray(definition.stages));
  const demos = Object.entries(demoLines) as unknown as Array<[string, Definition]>;
  expect(examples.length).toBeGreaterThanOrEqual(6);
  const strange: Definition = { stages: [{ id: "a", kind: "operation", operation: "x", contract: "y", args_template: { files: [{ $when: "{{run.vars.f?}}", path: "p" }], deep: { a: [1, null, { b: false }] } }, made_by_others: { z: 1 } }, { id: "b", kind: "future_kind", thing: [1] }], review_by: "telegram", other: 7 } as unknown as Definition;

  it.each([...examples, ...demos, ["with unknown parts", strange] as const])("%s: opens and saves the same JSON", async (_name, definition) => {
    const before = JSON.stringify(definition);
    await open(definition);
    if ([...host().querySelectorAll("button")].some((item) => item.textContent === "Open all steps")) await press(host(), "Open all steps");
    expect(onDraft).not.toHaveBeenCalled();
    // Change a name and change it back: nothing else may move.
    await fill(card(1), "Step name", "Something else");
    await fill(card(1), "Step name", String(definition.stages[0].label ?? ""));
    expect(JSON.stringify(draft.definition)).toBe(before);
    expect(control<HTMLTextAreaElement>(host(), "Definition JSON").value).toBe(JSON.stringify(definition, null, 2));
  });

  it("keeps what it does not know when a step is changed", async () => {
    await open(strange);
    expect(card(1).textContent).toContain("Made by others");
    await fill(card(1), "Step name", "New");
    expect(draft.definition).toEqual({ ...strange, stages: [{ ...strange.stages[0], label: "New" }, strange.stages[1]] });
  });
});

describe("working with steps", () => {
  const two: Definition = { stages: [list, { id: "tell", kind: "notify", message_template: "{{stages.list.output.title}} {{run.vars.site}}" }] };
  it("moves, copies, removes and brings back", async () => {
    await open(two);
    await press(card(2), "Move step 2 up");
    expect(draft.definition.stages.map((stage) => stage.id)).toEqual(["tell", "list"]);
    expect(card(1).textContent).toContain("which runs later");
    await press(card(1), "Move step 1 down");
    await press(card(1), "Copy step 1");
    expect(draft.definition.stages[1]).toEqual({ ...list, id: "list-copy" });
    await press(card(2), "Remove step 2");
    expect(draft.definition).toEqual(two);
    await press(host(), "Undo");
    expect(draft.definition.stages.map((stage) => stage.id)).toEqual(["list", "list-copy", "tell"]);
  });
  it("changes the references with the id, letter by letter, also over an id that is taken", async () => {
    await open(two);
    for (const id of ["lis", "", "t", "tell", "tell2"]) await fill(card(1), "Step id", id);
    expect(draft.definition.stages[0].id).toBe("tell2");
    expect(draft.definition.stages[1]).toEqual({ id: "tell", kind: "notify", message_template: "{{stages.tell2.output.title}} {{run.vars.site}}" });
  });
  it("gives back what was filled in when the kind is changed and changed back", async () => {
    await open(two);
    await fill(card(2), "What it does", "gate:review");
    await fill(card(2), "What it does", "notify");
    expect(draft.definition).toEqual(two);
  });
  it("renames a start value everywhere, and makes it optional", async () => {
    await open(two);
    await press(host(), "Rename site");
    await fill(host(), "New name", "address");
    await click([...host().querySelectorAll("button")].find((item) => item.textContent === "Rename"));
    expect(JSON.stringify(draft.definition)).not.toContain("vars.site");
    await tick(host(), "Must be given: address");
    expect(draft.definition.stages[0].args_template).toEqual({ site: "{{run.vars.address?}}" });
  });
  it("follows the JSON box, and the box follows the forms", async () => {
    await open(two);
    await fill(host(), "Definition JSON", JSON.stringify({ stages: [two.stages[1]] }));
    expect(host().querySelectorAll("[data-step]")).toHaveLength(1);
    expect(control(card(1), "Message").value).toBe(two.stages[1].message_template);
    await fill(card(1), "Message", "Hello");
    expect(JSON.parse(control(host(), "Definition JSON").value).stages[0].message_template).toBe("Hello");
  });
});

describe("mistakes", () => {
  it("says what is missing at its field, puts the cursor there, and does not save", async () => {
    await open();
    await fill(host(), "Name", "Check");
    await addStep("Call a tool");
    await fill(card(1), "Tool", "web.list_pages");
    expect(card(1).querySelector("[role='alert']")).toBeNull();
    await press(host(), "Save line");
    expect(onSave).not.toHaveBeenCalled();
    expect(card(1).querySelector("[role='alert']")?.textContent).toBe("“Site” is needed.");
    expect(nameOf(document.activeElement!, labelsNow())).toBe("Site (required)");
    await fill(card(1), "Site", "a");
    await press(host(), "Save line");
    expect(onSave).toHaveBeenCalledTimes(1);
  });
  it("does not call a tool missing while the list of tools is on its way", async () => {
    current = await render(<LineEditor draft={{ ...empty(), definition: { stages: [list] } }} isNew operations={[]} toolsLoading busy={false} onDraftChange={() => undefined} onSave={onSave} onClose={() => undefined} />);
    expect(card(1).textContent).toContain("Loading the tools…"); expect(card(1).textContent).not.toContain("not switched on");
  });

  it("shows the answer of the server at the step it is about", async () => {
    await open({ stages: [list] }, NO_SAMPLES, "Stage list argument site does not match its schema.");
    expect(card(1).querySelector("[role='alert']")?.textContent).toContain("argument site does not match");
    expect(serverProblem("Stage a.b needs an options_template list.", [{ id: "a.b", kind: "gate:choice" }])).toMatchObject({ stage: 0, field: "options_template" });
    expect(serverProblem("Line is too large.", [list])).toBeNull();
  });
  it("finds no fault in the examples except tools that are not there", () => {
    for (const definition of Object.values(demoLines) as unknown as Definition[]) expect(findProblems({ ...empty(), id: "x", name: "x", definition }, [])).toEqual([]);
  });
});

it("maps a list like the server does", () => {
  const fields = { v: "{{item.v}}", n: "{{item_index}}" };
  const items = [{ v: 2 }, { v: null }, { v: "a" }, {}, { v: true }, { v: 10 }];
  expect(applyMap({ fields, sort: { path: "v", order: "asc" } }, items).map((item) => item.n)).toEqual([4, 0, 5, 2, 1, 3]);
  expect(applyMap({ fields, sort: { path: "v", order: "desc" } }, items).map((item) => item.n)).toEqual([2, 5, 0, 4, 1, 3]);
  expect(applyMap({ fields, where: { path: "v", op: ">", value: 1 } }, items).map((item) => item.n)).toEqual([0, 5]);
  expect(applyMap({ fields, where: { path: "v", op: "=", value: null } }, items).map((item) => item.n)).toEqual([1, 3]);
  expect(applyMap({ fields, where: { path: "v", op: "exists" }, limit: 2 }, items)).toHaveLength(2);
});

/** A line with every kind of step and most of their boxes filled in. */
const FULL: Definition = { stages: [
  { ...list, args_template: { site: "{{run.vars.site}} now", limit: 5 }, retry: { max_attempts: 3 } } as Definition["stages"][number],
  { id: "sort", kind: "map", items_from: "stages.list.output.pages", filter: { path: "item.score", op: "lt", value: 50 }, sort: { by: "item.score", order: "asc" }, limit: 5, fields: { title: "{{item.url}}" } } as Definition["stages"][number],
  { id: "check", kind: "for_each", ...tool("web", "check_page"), items_from: "stages.list.output.pages", args_template: { url: "{{item.url}}" }, max_items: 10, max_parallel: 2 } as Definition["stages"][number],
  { id: "ask", kind: "gate:review", items: [{ id: "one", title: "Look", text: "Is this right?" }], reminder_hours: 2 } as Definition["stages"][number],
  { id: "choose", kind: "gate:choice", prompt: "Which one?", options: [{ id: "yes", label: "Yes" }, { id: "no", label: "No" }] } as Definition["stages"][number],
  { id: "only", kind: "condition", path: "stages.list.output.title", op: "eq", value: "x" } as Definition["stages"][number],
  { id: "tell", kind: "notify", message_template: "Done {{run.vars.site}}" },
] };

describe("typing", () => {
  it("keeps the cursor and every letter in all boxes of all kinds of steps", async () => {
    const all: string[] = [];
    let typed = 0;
    // One step at a time, so that a changed name in one of them does not empty the choices of the next.
    for (let step = 1; step <= FULL.stages.length; step += 1) {
      await open(structuredClone(FULL));
      if (!card(step).querySelector("input, textarea, select")) await click(card(step).querySelector<HTMLElement>("button[aria-expanded='false']"));
      card(step).querySelectorAll("details").forEach((item) => { item.open = true; });
      const result = await typingProblems(card(step), "ab c");
      typed += result.typed; all.push(...result.problems.map((problem) => `step ${step}, ${problem}`));
      current?.unmount(); document.body.innerHTML = "";
    }
    expect(all).toEqual([]);
    expect(typed).toBeGreaterThan(30);
  }, 60_000);

  it("keeps the cursor in the value picker", async () => {
    await open(structuredClone(FULL));
    await click(card(1).querySelector<HTMLElement>("button[aria-expanded='false']"));
    await press(card(1), "Insert a value into Site");
    const dialog = host().querySelector<HTMLElement>("[role='dialog']")!;
    expect((await typingProblems(dialog.querySelector("#value-picker-search")!.parentElement!, "si")).problems).toEqual([]);
    await fill(dialog, "Search", "");
    expect((await typingProblems(dialog, "ab")).problems.filter((problem) => !problem.includes("went away"))).toEqual([]);
    await fill(dialog, "Search", "");
    expect((await typingProblems(control(dialog, "Name of a new start value").parentElement!, "topic")).problems).toEqual([]);
  });
});
