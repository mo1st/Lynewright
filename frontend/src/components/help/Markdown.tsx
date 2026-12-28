import type { MouseEvent, ReactNode } from "react";
import { navigate } from "../../router";
import { helpPath } from "../../navigation";

/** A link inside the dashboard: a normal link that does not reload the page. */
export function followHelpLink(event: MouseEvent<HTMLAnchorElement>, path: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(path);
}

// Bold, code, and links to other topics. Everything else stays plain text, so a
// topic file can never add HTML or an outside address to the dashboard.
const INLINE = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)\s]*\))/;

function inline(text: string): ReactNode[] {
  return text.split(INLINE).map((part, index) => {
    if (index % 2 === 0) return part;
    if (part.startsWith("**")) return <strong key={index}>{inline(part.slice(2, -2))}</strong>;
    if (part.startsWith("`")) return <code key={index}>{part.slice(1, -1)}</code>;
    const [, label, target] = /^\[([^\]]+)\]\(([^)]*)\)$/.exec(part)!;
    const topic = /^help:([a-z0-9-]+)$/.exec(target)?.[1];
    if (!topic) return label;
    const path = helpPath(topic);
    return <a key={index} href={path} onClick={(event) => followHelpLink(event, path)}>{label}</a>;
  });
}

type Item = { text: string; children: Item[]; ordered: boolean };
type Block = { kind: "heading" | "paragraph"; text: string; level?: number } | { kind: "list"; ordered: boolean; items: Item[] };

function parse(source: string): Block[] {
  const blocks: Block[] = [];
  let open: Block | null = null;
  for (const line of source.replace(/\r\n/g, "\n").split("\n")) {
    const heading = /^(#{1,4})\s+(.*)$/.exec(line);
    const item = /^(\s*)(?:(-)|\d+\.)\s+(.*)$/.exec(line);
    if (!line.trim()) { open = null; continue; }
    if (heading) { blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] }); open = null; continue; }
    if (item) {
      const entry: Item = { text: item[3], children: [], ordered: !item[2] };
      const nested = item[1].length > 1;
      if (open?.kind === "list" && nested && open.items.length) open.items[open.items.length - 1].children.push(entry);
      else if (open?.kind === "list" && open.ordered === entry.ordered) open.items.push(entry);
      else { open = { kind: "list", ordered: entry.ordered, items: [entry] }; blocks.push(open); }
      continue;
    }
    if (open?.kind === "list") {
      let last = open.items[open.items.length - 1];
      if (last.children.length) last = last.children[last.children.length - 1];
      last.text += ` ${line.trim()}`;
    } else if (open?.kind === "paragraph") open.text += ` ${line.trim()}`;
    else { open = { kind: "paragraph", text: line.trim() }; blocks.push(open); }
  }
  return blocks;
}

function list(items: Item[], ordered: boolean, key?: number): ReactNode {
  const Tag = ordered ? "ol" : "ul";
  return <Tag key={key}>{items.map((item, index) => <li key={index}>{inline(item.text)}{item.children.length ? list(item.children, item.children[0].ordered) : null}</li>)}</Tag>;
}

export function Markdown({ source }: { source: string }) {
  return <>{parse(source).map((block, index) => {
    if (block.kind === "list") return list(block.items, block.ordered, index);
    if (block.kind === "paragraph") return <p key={index}>{inline(block.text)}</p>;
    const Heading = (block.level ?? 2) <= 2 ? "h2" : "h3";
    return <Heading key={index}>{inline(block.text)}</Heading>;
  })}</>;
}
