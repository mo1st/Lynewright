// What the line editor knows about steps. The rules follow backend/app/services/line_engine.py.
import type { ProductionLine, ProductionOperation, ProductionStage } from "../../../api/productionLinesClient";

export type Stage = ProductionStage;
export type Json = Record<string, unknown>;
export type Definition = ProductionLine["definition"];
export type Draft = Pick<ProductionLine, "id" | "name" | "project_id" | "enabled" | "definition">;

export const STAGE_ID = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$/;
export const TEMPLATE = /\{\{\s*([a-zA-Z0-9_.-]+\??)\s*\}\}/g;
const WHOLE_TEMPLATE = /^\{\{\s*([a-zA-Z0-9_.-]+\??)\s*\}\}$/;
export const FIELD_PATH = /^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$/;

export const OPERATION_KINDS = ["operation", "stepped_operation", "async_operation"];
export const isOperation = (kind: string) => OPERATION_KINDS.includes(kind);
export const isGate = (kind: string) => kind.startsWith("gate:");
/** Kinds that call an operation of an integration. */
export const callsTool = (kind: string) => isOperation(kind) || kind === "for_each";

export type StepKind = { kind: string; name: string; about: string };
export const STEP_KINDS: StepKind[] = [
  { kind: "operation", name: "Call a tool", about: "Runs one tool and keeps its answer." },
  { kind: "gate:review", name: "Ask a person", about: "Shows something and waits for a yes or a no." },
  { kind: "for_each", name: "Do it for every item", about: "Runs one tool again for every item of a list." },
  { kind: "map", name: "Sort and filter a list", about: "Keeps the items and the fields you need." },
  { kind: "condition", name: "Go on only if", about: "Ends the line quietly when there is nothing to do." },
  { kind: "notify", name: "Send a message", about: "Tells you what happened." },
  { kind: "gate:choice", name: "Let a person choose", about: "Offers up to eight options and waits for one." },
  { kind: "async_operation", name: "Start a long job", about: "Starts work that takes minutes or hours, and waits for it." },
  { kind: "stepped_operation", name: "Use a tool with its own steps", about: "For a tool that stops in between and asks for something." },
];
export const kindName = (kind: string) => STEP_KINDS.find((item) => item.kind === kind)?.name ?? kind;

/** Fields that the server works out by itself when a line is saved. They are kept, not shown. */
export const SERVER_FIELDS = new Set(["item_review", "operation_kind"]);
/** What belongs to one operation and must not stay when another one is chosen. */
export const STATUS_FIELDS = ["status_operation", "status_args_template", "status_ref_field", "async_ref_path"];

export function asObject(value: unknown): Json {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Json : {};
}
export const isObject = (value: unknown): value is Json => Boolean(value) && typeof value === "object" && !Array.isArray(value);
export const text = (value: unknown): string => value == null ? "" : typeof value === "string" ? value : typeof value === "number" || typeof value === "boolean" ? String(value) : "";
/** Words for a technical name: check_page → Check page. */
export function words(name: string): string {
  const plain = name.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/[_\-.]+/g, " ").trim();
  return plain.charAt(0).toUpperCase() + plain.slice(1);
}
/** The name of an input as a person reads it. */
export const inputName = (name: string, schema: unknown) => text(asObject(schema).title) || (/(^|_)schema$/i.test(name) ? "What the answer contains" : words(name));
export const short = (value: string, limit = 60) => value.length > limit ? `${value.slice(0, limit - 1).trimEnd()}…` : value;

/** A copy with one field changed. `undefined` takes the field away; all others stay as and where they are. */
export function withField<T extends Json>(source: T, key: string, value: unknown): T {
  if (value === undefined) {
    if (!(key in source)) return source;
    const next = { ...source } as Json;
    delete next[key];
    return next as T;
  }
  return { ...source, [key]: value };
}
export function withoutFields<T extends Json>(source: T, keys: string[]): T {
  return keys.reduce((current, key) => withField(current, key, undefined), source);
}

export const template = (path: string) => `{{${path}}}`;
/** The path when the whole value is one reference, such as {{run.vars.pages}}. */
export function wholePath(value: unknown): string | null {
  return typeof value === "string" ? value.match(WHOLE_TEMPLATE)?.[1] ?? null : null;
}
export const hasTemplate = (value: unknown): boolean => typeof value === "string" && value.search(TEMPLATE) >= 0;
export function templatePaths(value: unknown): string[] {
  if (typeof value === "string") return [...value.matchAll(TEMPLATE)].map((match) => match[1]);
  if (Array.isArray(value)) return value.flatMap(templatePaths);
  if (isObject(value)) return Object.values(value).flatMap(templatePaths);
  return [];
}
export const plainPath = (path: string) => path.replace(/\?$/, "");
export const isItemPath = (path: string) => /^item(?:\.|$)|^item_index$/.test(plainPath(path));

/** The step that a path reads. A step id may have dots, so the longest id that fits wins. */
export function stageOfPath(path: string, stages: Stage[]): { stage: Stage; rest: string[] } | null {
  const clean = plainPath(path);
  if (!clean.startsWith("stages.")) return null;
  const inside = clean.slice("stages.".length);
  const stage = [...stages].sort((left, right) => right.id.length - left.id.length).find((item) => item.id && (inside === item.id || inside.startsWith(`${item.id}.`)));
  return stage ? { stage, rest: inside.slice(stage.id.length).split(".").filter(Boolean) } : null;
}
/** Every path a step reads, also the one of a condition, which stands without braces. */
export function stagePaths(stage: Stage): string[] {
  const condition = stage.kind === "condition" ? text(asObject(stage.when).path) : "";
  return [...templatePaths(stage), ...(condition ? [condition] : [])];
}

function rewrite(value: unknown, change: (path: string) => string): unknown {
  if (typeof value === "string") {
    const next = value.replace(TEMPLATE, (found, path: string) => { const changed = change(path); return changed === path ? found : template(changed); });
    return next === value ? value : next;
  }
  if (Array.isArray(value)) { const next = value.map((item) => rewrite(item, change)); return next.some((item, index) => item !== value[index]) ? next : value; }
  if (isObject(value)) {
    const entries = Object.entries(value).map(([key, item]) => [key, rewrite(item, change)] as const);
    return entries.some(([key, item]) => item !== value[key]) ? Object.fromEntries(entries) : value;
  }
  return value;
}
/** Change the paths that the steps read. Steps without such a path stay the same objects. */
export function rewritePaths(stages: Stage[], change: (path: string) => string): Stage[] {
  return stages.map((stage) => {
    let next = rewrite(stage, change) as Stage;
    const when = asObject(next.when);
    if (next.kind === "condition" && typeof when.path === "string") {
      const path = change(when.path);
      if (path !== when.path) next = { ...next, when: { ...when, path } };
    }
    return next;
  });
}

/** Give a step a new id, and everything that names the old one with it. */
export function renameStage(definition: Definition, index: number, from: string, to: string): Definition {
  const prefix = `stages.${from}`;
  const moved = rewritePaths(definition.stages, (path) => path === prefix || path.startsWith(`${prefix}.`) ? `stages.${to}${path.slice(prefix.length)}` : path);
  const stages = moved.map((stage, position) => {
    let next = position === index ? { ...stage, id: to } : stage;
    if (next.redo_stage === from) next = { ...next, redo_stage: to };
    for (const field of ["on_content_failure", "regenerate"]) if (asObject(next[field]).rerun_from === from) next = { ...next, [field]: { ...asObject(next[field]), rerun_from: to } };
    if (asObject(next.review_edit).source_stage === from) next = { ...next, review_edit: { ...asObject(next.review_edit), source_stage: to } };
    return next;
  });
  const next: Json = { ...definition, stages };
  if (isObject(next.corrections)) next.corrections = renameInCorrections(next.corrections, from, to);
  return next as unknown as Definition;
}
function renameInCorrections(value: unknown, from: string, to: string): unknown {
  if (Array.isArray(value)) return value.map((item) => renameInCorrections(item, from, to));
  if (!isObject(value)) return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, ["stage", "rerun_from", "preview_until"].includes(key) && item === from ? to : renameInCorrections(item, from, to)]));
}

export function freeId(wanted: string, stages: Stage[], ownIndex = -1): string {
  const taken = new Set(stages.filter((_, index) => index !== ownIndex).map((stage) => stage.id));
  if (!taken.has(wanted)) return wanted;
  for (let count = 2; ; count += 1) if (!taken.has(`${wanted}-${count}`)) return `${wanted}-${count}`;
}
export function slug(name: string): string {
  return name.normalize("NFKD").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60).replace(/-+$/, "");
}

export function newStage(kind: string, id: string): Stage {
  if (isOperation(kind)) return { id, kind, operation_id: "", contract: "", operation: "", args_template: {} };
  if (kind === "for_each") return { id, kind, items: "", operation_id: "", contract: "", operation: "", input: {}, on_item_error: "continue" };
  if (kind === "map") return { id, kind, items: "", fields: {} };
  if (kind === "gate:choice") return { id, kind, options_template: [{ label: "" }, { label: "" }] };
  if (kind === "gate:review") return { id, kind, items_template: [{ label: "" }] };
  if (kind === "condition") return { id, kind, when: { path: "", truthy: true, action: "stop" } };
  if (kind === "notify") return { id, kind, message_template: "" };
  return { id, kind };
}
const COMMON_FIELDS = ["id", "label", "title", "description"];
/** The same step with another kind: name and note stay, the rest starts anew. */
export function changedKind(stage: Stage, kind: string): Stage {
  const kept = Object.fromEntries(COMMON_FIELDS.filter((key) => key in stage).map((key) => [key, stage[key]]));
  // The three ways to call an operation differ only in how the engine waits for it.
  if (isOperation(stage.kind) && isOperation(kind)) return { ...stage, kind };
  if (callsTool(stage.kind) && callsTool(kind)) {
    const base = { ...newStage(kind, stage.id), ...kept, operation_id: stage.operation_id ?? "", contract: stage.contract ?? "", operation: stage.operation ?? "" } as Stage;
    return kind === "for_each" ? { ...base, input: asObject(stage.args_template) } : { ...base, args_template: asObject(stage.input ?? stage.args_template) };
  }
  return { ...newStage(kind, stage.id), ...kept } as Stage;
}

/** `for_each` keeps its arguments in `input`; the server writes a copy into `args_template`. */
export const argumentsField = (stage: Stage) => stage.kind === "for_each" ? "input" : "args_template";
export function argumentsOf(stage: Stage): unknown {
  return stage.kind === "for_each" ? stage.input ?? stage.args_template ?? {} : stage.args_template ?? {};
}
export function withArguments(stage: Stage, value: unknown): Stage {
  const next = { ...stage, [argumentsField(stage)]: value };
  if (stage.kind === "for_each" && "args_template" in stage) next.args_template = value;
  return next;
}

export function stageOperation(stage: Json, operations: ProductionOperation[]): ProductionOperation | undefined {
  const id = text(stage.operation_id);
  const contract = text(stage.contract);
  const name = text(stage.operation_name) || text(stage.operation);
  return operations.find((item) => id && item.operation_id === id)
    || operations.find((item) => item.contract === contract && item.operation === name)
    || (!contract && name ? operations.find((item) => item.operation_id === name || `${item.contract}.${item.operation}` === name) : undefined);
}
export const operationName = (stage: Json, operation?: ProductionOperation) => words(operation?.operation || text(stage.operation_name) || text(stage.operation) || "a tool");
/** An operation that only starts its work says so; then the engine must wait for the job. */
export function kindForOperation(kind: string, operation: ProductionOperation): string {
  if (kind === "for_each") return kind;
  if (operation.async) return "async_operation";
  if (operation.run_actions?.length) return "stepped_operation";
  return kind === "async_operation" ? kind : "operation";
}
/** Take over another operation: its own status fields go, and arguments it does not know are not carried along. */
export function withOperation(stage: Stage, operation: ProductionOperation | undefined): Stage {
  const base = withoutFields(stage, [...STATUS_FIELDS, "operation_name", "operation_kind"]);
  const known = operation?.schema?.properties;
  const args = argumentsOf(stage);
  const kept = known && isObject(args) ? Object.fromEntries(Object.entries(args).filter(([key]) => key in known)) : {};
  return withArguments({ ...base, kind: operation ? kindForOperation(stage.kind, operation) : stage.kind,
    operation_id: operation?.operation_id ?? "", contract: operation?.contract ?? "", operation: operation?.operation ?? "" } as Stage, kept);
}

export const stageName = (stage: Stage, index: number) => text(stage.label) || text(stage.title && stage.kind !== "notify" ? stage.title : "") || (/^(step|stage)-\d+$/.test(stage.id) || !stage.id ? `Step ${index + 1}` : words(stage.id));
/** Steps before this one whose work can be done again: no question may lie in between. */
export function rerunTargets(stages: Stage[], index: number, includeSelf: boolean): Stage[] {
  const found: Stage[] = includeSelf && isOperation(stages[index]?.kind) ? [stages[index]] : [];
  for (let position = index - 1; position >= 0 && !isGate(stages[position].kind); position -= 1) {
    if (isOperation(stages[position].kind)) found.unshift(stages[position]);
  }
  return found;
}
