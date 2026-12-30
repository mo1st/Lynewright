/** Types into every text box of a screen, one letter at a time, and says which box lost the cursor or a letter. */
import { act } from "react";

type Box = HTMLInputElement | HTMLTextAreaElement;
const boxes = (host: ParentNode) => [...host.querySelectorAll<Box>("textarea, input")].filter((box) => !box.disabled && !box.readOnly && !["checkbox", "radio", "color", "date", "time", "range", "file"].includes(box.type));
const nameOf = (host: ParentNode, box: Box) => box.getAttribute("aria-label") ?? [...host.querySelectorAll("label")].find((label) => label.htmlFor === box.id || label.contains(box))?.textContent ?? box.id;

export async function typingProblems(host: ParentNode, text = "a1 b"): Promise<{ typed: number; problems: string[] }> {
  const problems: string[] = [];
  const count = boxes(host).length;
  for (let index = 0; index < count; index += 1) {
    const box = boxes(host)[index];
    if (!box) { problems.push(`box ${index} went away`); continue; }
    const name = nameOf(host, box);
    const numeric = ["numeric", "decimal"].includes(box.inputMode);
    const before = box.value;
    const wanted = numeric ? "12" : text;
    box.focus();
    for (const letter of wanted) {
      const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(box), "value")?.set;
      await act(async () => { setter?.call(box, box.value + letter); box.dispatchEvent(new Event("input", { bubbles: true })); await new Promise((resolve) => setTimeout(resolve, 0)); });
      if (document.activeElement !== box) { problems.push(`${name}: the cursor left after “${letter}”`); break; }
    }
    if (box.isConnected && box.value !== before + wanted) problems.push(`${name}: shows “${box.value}” instead of “${before + wanted}”`);
  }
  return { typed: count, problems };
}
