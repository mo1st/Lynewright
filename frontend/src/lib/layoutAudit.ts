/**
 * Layout audit: finds the faults a person sees as "things overlap".
 *
 * It measures the rendered page, so it works for every screen without knowing
 * the screen. Used by the design gallery in development and by the Playwright
 * layout walk (e2e/layout.spec.ts), which fails when a screen has a finding.
 */
export type LayoutFinding = {
  kind: "overlap" | "sticks-out" | "page-scroll" | "squeezed";
  what: string;
  other?: string;
  by?: number;
};

type Box = { element: Element; left: number; top: number; right: number; bottom: number; text: boolean };

const CONTROL = "button, a[href], input:not([type='hidden']), select, textarea, summary, [role='tab'], [role='button'], [role='switch']";
const TOLERANCE = 2;

function describe(element: Element): string {
  const text = (element.getAttribute("aria-label") || (element as HTMLElement).innerText || (element as HTMLInputElement).placeholder || "")
    .replace(/\s+/g, " ").trim().slice(0, 40);
  const id = element.id ? `#${element.id}` : "";
  const name = String(element.getAttribute("class") || "").split(/\s+/).filter(Boolean).slice(0, 2).map((part) => `.${part.replace(/^_|_[a-z0-9]{4,}_\d+$/gi, "")}`).join("");
  return `${element.tagName.toLowerCase()}${id}${name}${text ? ` "${text}"` : ""}`;
}

function hidden(element: Element, style: CSSStyleDeclaration): boolean {
  if (style.visibility !== "visible" || style.display === "none" || Number(style.opacity) === 0) return true;
  if (style.clipPath && style.clipPath !== "none") return true;
  // The body of a closed disclosure still reports a size although nothing is drawn.
  const closed = element.closest("details:not([open])");
  if (closed && !element.closest("summary")) return true;
  if (typeof element.checkVisibility === "function" && !element.checkVisibility()) return true;
  return Boolean(element.closest("[aria-hidden='true'], .sr-only"));
}

function layer(element: Element): Element | null {
  // Things drawn above the page on purpose (dialogs, menus, toasts, sticky bars) only compare with their own layer.
  for (let node: Element | null = element; node && node !== document.body; node = node.parentElement) {
    const position = getComputedStyle(node).position;
    if (position === "fixed" || position === "sticky" || position === "absolute") return node;
  }
  return null;
}

function directText(element: Element): Range | null {
  const nodes = Array.from(element.childNodes).filter((node) => node.nodeType === Node.TEXT_NODE && (node.textContent ?? "").trim().length > 0);
  if (!nodes.length) return null;
  const range = document.createRange();
  range.setStartBefore(nodes[0]);
  range.setEndAfter(nodes[nodes.length - 1]);
  return range;
}

function collect(root: Element): Box[] {
  const boxes: Box[] = [];
  const view = { width: document.documentElement.clientWidth, height: Math.max(document.documentElement.scrollHeight, window.innerHeight) };
  for (const element of Array.from(root.querySelectorAll("*"))) {
    if (element instanceof SVGElement && element.tagName.toLowerCase() !== "svg") continue;
    const style = getComputedStyle(element);
    if (hidden(element, style)) continue;
    const control = element.matches(CONTROL);
    const range = control ? null : directText(element);
    if (!control && !range) continue;
    // Text is measured line by line: a sentence that wraps is several boxes, not one tall box.
    const raws = control ? [element.getBoundingClientRect()] : Array.from(range!.getClientRects());
    for (const raw of raws) {
      // Only the part a person can see counts: text cut off by its own box (an ellipsis, a scroll area) is not on top of anything.
      const rect = { left: raw.left, top: raw.top, right: raw.right, bottom: raw.bottom };
      for (let clip = control ? element.parentElement : element; clip && clip !== document.body; clip = clip.parentElement) {
        const clipStyle = getComputedStyle(clip);
        if (clipStyle.overflowX === "visible" && clipStyle.overflowY === "visible") continue;
        const bounds = clip.getBoundingClientRect();
        if (clipStyle.overflowX !== "visible") { rect.left = Math.max(rect.left, bounds.left); rect.right = Math.min(rect.right, bounds.right); }
        if (clipStyle.overflowY !== "visible") { rect.top = Math.max(rect.top, bounds.top); rect.bottom = Math.min(rect.bottom, bounds.bottom); }
      }
      if (rect.right - rect.left < 4 || rect.bottom - rect.top < 4) continue;
      if (rect.right < 0 || rect.left > view.width) continue;
      boxes.push({ element, left: rect.left, top: rect.top + window.scrollY, right: rect.right, bottom: rect.bottom + window.scrollY, text: !control });
    }
  }
  return boxes;
}

export function auditLayout(root: Element = document.body, limit = 60): LayoutFinding[] {
  const findings: LayoutFinding[] = [];
  const seen = new Set<string>();
  const add = (finding: LayoutFinding) => {
    const key = `${finding.kind}|${finding.what}|${finding.other ?? ""}`;
    if (seen.has(key) || findings.length >= limit) return;
    seen.add(key);
    findings.push(finding);
  };

  const page = document.documentElement;
  if (page.scrollWidth > page.clientWidth + TOLERANCE) add({ kind: "page-scroll", what: "the whole page scrolls sideways", by: page.scrollWidth - page.clientWidth });

  const boxes = collect(root);
  const layers = new Map<Element, Element | null>();
  const layerOf = (element: Element) => { if (!layers.has(element)) layers.set(element, layer(element)); return layers.get(element) ?? null; };

  for (let i = 0; i < boxes.length; i += 1) {
    const a = boxes[i];
    for (let j = i + 1; j < boxes.length; j += 1) {
      const b = boxes[j];
      const width = Math.min(a.right, b.right) - Math.max(a.left, b.left);
      const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
      if (width <= TOLERANCE || height <= TOLERANCE) continue;
      if (a.element === b.element || a.element.contains(b.element) || b.element.contains(a.element)) continue;
      if (layerOf(a.element) !== layerOf(b.element)) continue;
      add({ kind: "overlap", what: describe(a.element), other: describe(b.element), by: Math.round(Math.min(width, height)) });
    }
  }

  for (const box of boxes) {
    // A control or a line of text that pokes out of the box that is meant to hold it.
    let holder = box.element.parentElement;
    for (let depth = 0; holder && holder !== document.body && depth < 4; depth += 1, holder = holder.parentElement) {
      const style = getComputedStyle(holder);
      const framed = style.borderLeftWidth !== "0px" || style.borderRightWidth !== "0px" || (style.backgroundColor !== "rgba(0, 0, 0, 0)" && style.backgroundColor !== "transparent");
      if (!framed) continue;
      if (style.overflowX !== "visible") break;
      const rect = holder.getBoundingClientRect();
      const over = Math.max(box.right - rect.right, rect.left - box.left);
      if (over > TOLERANCE) add({ kind: "sticks-out", what: describe(box.element), other: describe(holder), by: Math.round(over) });
      break;
    }
    if (!box.text) {
      const element = box.element as HTMLElement;
      const style = getComputedStyle(element);
      const tag = element.tagName.toLowerCase();
      if ((tag === "button" || tag === "a") && style.overflowX === "visible" && element.scrollWidth > element.clientWidth + TOLERANCE) {
        add({ kind: "squeezed", what: describe(element), by: element.scrollWidth - element.clientWidth });
      }
      if ((tag === "input" || tag === "select" || tag === "textarea") && !["checkbox", "radio", "range", "file", "color"].includes((element as HTMLInputElement).type) && box.right - box.left < 56) {
        add({ kind: "squeezed", what: describe(element), by: Math.round(box.right - box.left) });
      }
    }
  }
  return findings;
}
