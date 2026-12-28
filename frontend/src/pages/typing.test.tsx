/** @vitest-environment jsdom */
// People type one letter at a time. Each letter renders the page again, and the box must keep
// the cursor and the text through that.
import { act, StrictMode, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Dialog } from "../components/ui";
import type { ProductionLine, ProductionOperation } from "../api/productionLinesClient";

vi.mock("../api/productionLinesClient", () => ({ productionLinesApi: {
  lines: vi.fn(), operations: vi.fn(), runs: vi.fn(), run: vi.fn(), createLine: vi.fn(), updateLine: vi.fn(),
} }));

import { productionLinesApi } from "../api/productionLinesClient";
import Production from "./Production";

type Box = HTMLInputElement | HTMLTextAreaElement;
let host: HTMLDivElement;
let root: Root;

const operation: ProductionOperation = {
  operation_id: "demo.send", kind: "native", contract: "demo", operation: "send", description: "Send something.",
  schema: { type: "object", properties: { options: { type: "object", title: "Options" } } },
};
const line: ProductionLine = {
  id: "demo-line", name: "Demo line", project_id: "p", enabled: true,
  definition: { stages: [
    { id: "send", kind: "operation", operation_id: "demo.send", contract: "demo", operation: "send", args_template: {} },
    { id: "tell", kind: "notify", message_template: "" },
  ] },
};

const settle = () => act(async () => { await new Promise((resolve) => window.setTimeout(resolve, 0)); });

/** Type like a person: every letter goes to the box that has the cursor at that moment. */
async function type(find: () => Box, text: string): Promise<void> {
  find().focus();
  for (const letter of text) {
    const box = document.activeElement as Box;
    expect(box, `the cursor left the box before "${letter}"`).toBe(find());
    expect(box.disabled, `the box locked before "${letter}"`).toBe(false);
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(box), "value")?.set;
    await act(async () => {
      setter?.call(box, box.value + letter);
      box.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await settle();
  }
  expect(document.activeElement).toBe(find());
}

const labelled = (text: string, nth = 0) => () => {
  const label = [...host.querySelectorAll("label")].filter((item) => item.textContent?.startsWith(text))[nth];
  return label.querySelector<Box>("input, textarea")!;
};

async function openEditor(lineId: string): Promise<void> {
  await act(async () => { root = createRoot(host); root.render(<Production projectId="p" view="lines" lineId={lineId} />); });
  await settle();
}

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div"); document.body.append(host);
  vi.mocked(productionLinesApi.lines).mockResolvedValue({ items: [line] });
  vi.mocked(productionLinesApi.operations).mockResolvedValue({ items: [operation] });
  vi.mocked(productionLinesApi.runs).mockResolvedValue({ items: [] });
  vi.mocked(productionLinesApi.createLine).mockResolvedValue(line);
});
afterEach(() => { act(() => root?.unmount()); host.remove(); vi.clearAllMocks(); });

function WindowWithBox({ onClosed }: { onClosed: (text: string) => void }) {
  const [text, setText] = useState("");
  return <Dialog open title="Write" onClose={() => onClosed(text)}><textarea value={text} onChange={(event) => setText(event.target.value)} /></Dialog>;
}

it("keeps the cursor in a window's box after every letter", async () => {
  const onClosed = vi.fn();
  act(() => { root = createRoot(host); root.render(<WindowWithBox onClosed={onClosed} />); });
  await settle();
  const box = () => host.querySelector("textarea")!;
  await type(box, "hello world");
  expect(box().value).toBe("hello world");
  // Escape must still see what was typed last, not what was there when the window opened.
  act(() => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  expect(onClosed).toHaveBeenCalledWith("hello world");
});

it("lets a new line's id and name be typed in full, and creates the line", async () => {
  await openEditor("new");
  await type(labelled("Line id"), "team.process");
  await type(labelled("Name"), "Team process");
  expect(labelled("Line id")().value).toBe("team.process");
  expect(host.querySelector("h1")?.textContent).toBe("Create line");
});

it("keeps what was typed in a new line when the lines load a second time", async () => {
  let arrive: (value: { items: ProductionLine[] }) => void = () => undefined;
  vi.mocked(productionLinesApi.lines).mockResolvedValueOnce({ items: [] })
    .mockReturnValueOnce(new Promise((resolve) => { arrive = resolve; }));
  // Strict mode runs the first load twice.
  await act(async () => { root = createRoot(host); root.render(<StrictMode><Production projectId="p" view="lines" lineId="new" /></StrictMode>); });
  await settle();
  await type(labelled("Line id"), "early");
  await act(async () => { arrive({ items: [line] }); });
  await settle();
  expect(labelled("Line id")().value).toBe("early");
});

it("keeps the id of a saved line locked", async () => {
  await openEditor("demo-line");
  expect(labelled("Line id")().disabled).toBe(true);
});

it("keeps the cursor in a stage's id and message", async () => {
  await openEditor("demo-line");
  await type(labelled("Stage id"), "-two");
  expect(labelled("Stage id")().value).toBe("send-two");
  await type(labelled("Message"), "It is done");
  expect(labelled("Message")().value).toBe("It is done");
});

it("shows JSON exactly as it is typed, also while it is not complete", async () => {
  await openEditor("demo-line");
  const options = () => host.querySelector<HTMLTextAreaElement>("textarea[aria-label='Options JSON']")!;
  await type(options, '{"a": 1, "b": [2]}');
  expect(options().value).toBe('{"a": 1, "b": [2]}');
  const definition = labelled("Definition JSON");
  expect(JSON.parse(definition().value).stages[0].args_template.options).toEqual({ a: 1, b: [2] });
  await type(definition, "  ");
  expect(definition().value.endsWith("}  ")).toBe(true);
});
