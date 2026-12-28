/** Small helpers for the assistant screens' tests. */
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";

export async function render(node: ReactNode) {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.createElement("div"); document.body.append(host);
  const root: Root = createRoot(host);
  await act(async () => { root.render(node); await new Promise((resolve) => setTimeout(resolve, 0)); });
  return { host, unmount: () => act(() => root.unmount()) };
}

export const button = (host: ParentNode, label: string) => [...host.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === label);

export async function click(element: HTMLElement | undefined | null) {
  if (!element) throw new Error("Nothing to click");
  await act(async () => { element.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
}

export async function type(element: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement, value: string) {
  const prototype = element instanceof HTMLSelectElement ? HTMLSelectElement.prototype : element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(element, value);
    element.dispatchEvent(new Event(element instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}
