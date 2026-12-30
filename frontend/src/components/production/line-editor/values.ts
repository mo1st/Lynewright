// The values a step can use: start values, results of earlier steps, and the item of a list.
// They come from the declared output schemas and, when there is one, from the last run.
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { argumentsOf, asObject, isGate, isItemPath, isObject, isOperation, plainPath, stageName, stageOfPath, stageOperation, stagePaths, text, templatePaths, wholePath, words, type Definition, type Json, type Stage } from "./model";

/** What the last run had. `items` and `failed` exist only for a step that repeats. */
export type StageSample = { output?: unknown; items?: unknown[]; failed?: unknown[] };
export type Samples = { vars: Json; stages: Record<string, StageSample> };
export const NO_SAMPLES: Samples = { vars: {}, stages: {} };

export type ValueType = "text" | "number" | "boolean" | "list" | "group" | "unknown";
export type ValueOption = { path: string; label: string; type: ValueType; sample?: unknown };
export type ValueGroup = { key: string; title: string; about?: string; options: ValueOption[]; /** Start of a path for a field that nobody declared. */ base?: string };
export type ItemShape = { schema?: Json; sample?: unknown };

const LIST = (items: unknown): Json => ({ type: "array", items });
const NUMBER = { type: "integer" };

const TYPE_WORDS: Record<ValueType, string> = { text: "Text", number: "Number", boolean: "Yes or no", list: "List", group: "Group of values", unknown: "" };
export const typeWord = (type: ValueType) => TYPE_WORDS[type];

export function schemaType(schema: unknown, sample?: unknown): ValueType {
  const raw = asObject(schema).type;
  const type = Array.isArray(raw) ? raw.find((item) => item !== "null") : raw;
  if (type === "string") return "text";
  if (type === "integer" || type === "number") return "number";
  if (type === "boolean") return "boolean";
  if (type === "array") return "list";
  if (type === "object" || asObject(schema).properties) return "group";
  if (Array.isArray(sample)) return "list";
  if (sample !== undefined && sample !== null) return typeof sample === "string" ? "text" : typeof sample === "number" ? "number" : typeof sample === "boolean" ? "boolean" : "group";
  return "unknown";
}

export function schemaAt(schema: unknown, path: string[]): Json | undefined {
  let current = asObject(schema);
  for (const part of path) {
    current = /^\d+$/.test(part) && current.items ? asObject(current.items) : asObject(asObject(current.properties)[part]);
    if (!Object.keys(current).length) return undefined;
  }
  return current;
}
export function sampleAt(value: unknown, path: string[]): unknown {
  let current = value;
  for (const part of path) {
    if (Array.isArray(current) && /^\d+$/.test(part)) current = current[Number(part)];
    else if (isObject(current) && Object.prototype.hasOwnProperty.call(current, part)) current = current[part];
    else return undefined;
  }
  return current;
}

/** Tools of Lynewright whose answer depends on what they are asked for, so no fixed schema can describe it. */
function answerFromArguments(stage: Stage): Json | undefined {
  const args = asObject(argumentsOf(stage));
  const artifacts = LIST({ type: "object", properties: { artifact_id: { type: "string" }, sha256: { type: "string" }, bytes: NUMBER } });
  if (stage.operation === "generate_json" && isObject(args.schema)) return { type: "object", properties: { document: args.schema, artifacts } };
  if (stage.operation === "fetch_json" && isObject(args.fields)) {
    return { type: "object", properties: { items: LIST({ type: "object", properties: Object.fromEntries(Object.keys(args.fields).map((key) => [key, {}])) }), artifacts } };
  }
  return undefined;
}

function operationAnswer(stage: Stage, operations: ProductionOperation[]): Json {
  const operation = stageOperation(stage, operations);
  const declared = asObject(operation?.output_schema);
  const statusId = text(asObject(operation?.async).status_operation_id);
  const status = stageOperation(asObject(stage.status_operation), operations) ?? operations.find((item) => statusId && (item.operation_id === statusId || (item.integration_id === operation?.integration_id && item.contract === operation?.contract && item.operation === statusId)));
  const finished = asObject(status?.output_schema);
  if (Object.keys(finished).length) return { ...declared, ...finished, properties: { ...asObject(declared.properties), ...asObject(finished.properties) } };
  return Object.keys(declared).length ? declared : answerFromArguments(stage) ?? {};
}

/** What one item of a map step looks like. */
export function mappedShape(fields: Json, item: ItemShape): Json {
  const properties = Object.fromEntries(Object.entries(fields).map(([name, value]) => {
    const path = wholePath(value);
    if (path === null) return [name, { type: value === null ? "null" : Array.isArray(value) ? "array" : typeof value }];
    const clean = plainPath(path);
    if (clean === "item_index") return [name, NUMBER];
    return [name, (clean === "item" ? item.schema : schemaAt(item.schema, clean.split(".").slice(1))) ?? {}];
  }));
  return { type: "object", properties };
}

/** The result of a step as one schema with the parts `output`, and for a repeated step `items` and `failed`. */
export function resultSchema(stage: Stage, before: Stage[], operations: ProductionOperation[]): Json {
  const answer = (properties: Json): Json => ({ type: "object", properties: { output: { type: "object", properties } } });
  if (stage.kind === "for_each") {
    return { type: "object", properties: {
      items: LIST(operationAnswer(stage, operations)),
      failed: LIST({ type: "object", properties: { index: NUMBER, input: {}, error: { type: "string" } } }),
      output: { type: "object", properties: { total: NUMBER, succeeded: NUMBER, failed: NUMBER, skipped: NUMBER } },
    } };
  }
  if (stage.kind === "map") return answer({ items: LIST(mappedShape(asObject(stage.fields), itemOf(stage.items, before, operations))) });
  if (stage.kind === "gate:review") {
    const shown = LIST(itemOf(stage.items_template, before, operations).schema ?? {});
    return answer(reviewsEachItem(stage, before) ? { approved: shown, rejected: shown } : { approved: { type: "boolean" } });
  }
  if (stage.kind === "gate:choice") {
    const first = Array.isArray(stage.options_template) ? Object.fromEntries(Object.keys(asObject(stage.options_template[0])).map((key) => [key, { type: "string" }]))
      : asObject(asObject(itemOf(stage.options_template, before, operations).schema).properties);
    return answer(Object.keys(first).length ? first : { label: { type: "string" } });
  }
  if (stage.kind === "notify") return answer({ message: { type: "string" } });
  if (stage.kind === "condition") return answer({ matched: { type: "boolean" } });
  return { type: "object", properties: { output: operationAnswer(stage, operations) } };
}

/** A person answers for every single item when the list comes from a step that repeats. */
export function reviewsEachItem(stage: Stage, before: Stage[]): boolean {
  return templatePaths(stage.items_template).some((path) => { const found = stageOfPath(path, before); return found?.stage.kind === "for_each" && found.rest[0] === "items"; });
}

const FILES = ["media_refs", "artifacts", "media", "media_id"];
/** Fields that tell about the work and not about its result. */
const ABOUT_THE_WORK = /^(status|state|error|progress|message|created_at|updated_at)$|(^|_)(id|ref|sha256)$/;
/** A question about the step before it: its files, or its first text. Empty when the tool does not say what it returns. */
export function questionAbout(before: Stage[], operations: ProductionOperation[]): Json {
  const last = before[before.length - 1];
  if (!last || !isOperation(last.kind)) return { label: "" };
  const answer = asObject(operationAnswer(last, operations).properties);
  const from = (name: string) => `{{stages.${last.id}.output.${name}}}`;
  const file = FILES.find((name) => name in answer);
  const words = Object.keys(answer).find((name) => schemaType(answer[name]) === "text" && !FILES.includes(name) && !ABOUT_THE_WORK.test(name));
  return { label: "Is this right?", ...(words ? { text: from(words) } : {}), ...(file ? { [file === "media_id" ? file : "media_refs"]: from(file) } : {}) };
}
/** A new review shows the result it asks about, so nobody has to say yes to an empty page. */
export function withQuestion(stage: Stage, before: Stage[], operations: ProductionOperation[]): Stage {
  return stage.kind === "gate:review" ? { ...stage, items_template: [questionAbout(before, operations)] } : stage;
}

/** The declared shape of one item of the list that a reference names. */
export function itemOf(reference: unknown, before: Stage[], operations: ProductionOperation[], samples: Samples = NO_SAMPLES): ItemShape {
  const path = wholePath(reference);
  if (path === null) return {};
  const found = stageOfPath(path, before);
  const list = sampleOf(path, samples, before);
  const sample = Array.isArray(list) ? list.find((item) => item != null) : undefined;
  if (!found) return { sample };
  const position = before.indexOf(found.stage);
  const schema = schemaAt(resultSchema(found.stage, before.slice(0, position), operations), found.rest);
  return { schema: schemaType(schema) === "list" ? asObject(schema?.items) : undefined, sample };
}

/** What the last run had at this path, or undefined. */
export function sampleOf(path: string, samples: Samples, stages: Stage[]): unknown {
  const clean = plainPath(path);
  if (clean === "run.vars") return samples.vars;
  if (clean.startsWith("run.vars.")) return sampleAt(samples.vars, clean.split(".").slice(2));
  const found = stageOfPath(clean, stages);
  return found ? sampleAt(samples.stages[found.stage.id], found.rest) : undefined;
}
export function typeOf(path: string, stages: Stage[], operations: ProductionOperation[], samples: Samples): ValueType {
  const found = stageOfPath(path, stages);
  const schema = found ? schemaAt(resultSchema(found.stage, stages.slice(0, stages.indexOf(found.stage)), operations), found.rest) : undefined;
  return schemaType(schema, sampleOf(path, samples, stages));
}

const partWord = (part: string) => /^\d+$/.test(part) ? part === "0" ? "first" : `number ${Number(part) + 1}` : part.replace(/[_-]+/g, " ");
/** A path in words: items.0.name → items › first › name. */
export const pathWords = (parts: string[]) => parts.map(partWord).join(" › ");

const MAX_DEPTH = 5;
const MAX_OPTIONS = 120;
function collect(schema: unknown, sample: unknown, path: string, parts: string[], into: ValueOption[], depth = 0): void {
  if (into.length >= MAX_OPTIONS || depth > MAX_DEPTH) return;
  const type = schemaType(schema, sample);
  if (parts.length) into.push({ path, label: pathWords(parts), type, sample });
  if (type === "list") {
    const items = asObject(schema).items;
    const first = Array.isArray(sample) ? sample[0] : undefined;
    if (schemaType(items, first) === "group") collectFields(items, first, `${path}.0`, [...parts, "0"], into, depth + 1);
    return;
  }
  if (type === "group" || !parts.length) collectFields(schema, sample, path, parts, into, depth);
}
function collectFields(schema: unknown, sample: unknown, path: string, parts: string[], into: ValueOption[], depth: number): void {
  const names = new Set([...Object.keys(asObject(asObject(schema).properties)), ...Object.keys(asObject(sample))]);
  for (const name of names) {
    // A name with other letters cannot stand in a reference.
    if (/^[a-zA-Z0-9_-]+$/.test(name)) collect(asObject(asObject(schema).properties)[name], asObject(sample)[name], `${path}.${name}`, [...parts, name], into, depth + 1);
  }
}

/** The fields one item has, for the choice inside a repeated step or a list step. */
export function itemOptions(item: ItemShape): ValueOption[] {
  const found: ValueOption[] = [];
  collectFields(item.schema, item.sample, "item", [], found, 0);
  return found.slice(0, MAX_OPTIONS);
}

export type StartValue = { name: string; steps: number[]; needed: boolean; /** Read by more than conditions, for which a missing value is no error. */ required: boolean };
// The engine sets these itself while a run goes on.
const ENGINE_VALUES = new Set(["recovery", "review_feedback", "choice_dropped", "correction"]);
/** The values a run is started with. A line has no list of its own for them: they are what its steps read. */
export function startValues(definition: Definition): StartValue[] {
  const found = new Map<string, StartValue>();
  definition.stages.forEach((stage, index) => {
    for (const path of stagePaths(stage)) {
      const name = plainPath(path).startsWith("run.vars.") ? plainPath(path).split(".")[2] : "";
      if (!name || ENGINE_VALUES.has(name)) continue;
      const entry = found.get(name) ?? { name, steps: [], needed: false, required: false };
      if (!entry.steps.includes(index)) entry.steps.push(index);
      // A missing value only means that a condition does not match.
      if (!(stage.kind === "condition" && text(asObject(stage.when).path) === path)) { entry.required = true; if (!path.endsWith("?")) entry.needed = true; }
      found.set(name, entry);
    }
  });
  return [...found.values()];
}

/** Everything that step number `index` may read, nearest first. */
export function valueGroups({ definition, index, operations, samples, item, extraNames = [] }: {
  definition: Definition; index: number; operations: ProductionOperation[]; samples: Samples; item?: ItemShape; extraNames?: string[];
}): ValueGroup[] {
  const stages = definition.stages;
  const before = stages.slice(0, index);
  const groups: ValueGroup[] = [];
  if (item) groups.push({ key: "item", title: "The item", about: "The one item of the list that is being worked on.", base: "item", options: [
    ...itemOptions(item), { path: "item", label: "the whole item", type: schemaType(item.schema, item.sample), sample: item.sample }, { path: "item_index", label: "its place in the list, from 0", type: "number" },
  ] });
  const names = new Set([...startValues(definition).map((entry) => entry.name), ...extraNames, ...Object.keys(samples.vars).filter((name) => /^[a-zA-Z0-9_-]+$/.test(name) && !ENGINE_VALUES.has(name))]);
  groups.push({ key: "vars", title: "Start values", about: "Given when the line is started.", options: [...names].map((name) => ({ path: `run.vars.${name}`, label: name.replace(/[_-]+/g, " "), type: schemaType(undefined, samples.vars[name]), sample: samples.vars[name] })) });
  for (let position = before.length - 1; position >= 0; position -= 1) {
    const stage = before[position];
    if (!stage.id) continue;
    const options: ValueOption[] = [];
    const schema = resultSchema(stage, before.slice(0, position), operations);
    const sample = samples.stages[stage.id];
    const parts = asObject(schema.properties);
    if (parts.items) options.push({ path: `stages.${stage.id}.items`, label: "all results", type: "list", sample: sample?.items });
    if (parts.failed) options.push({ path: `stages.${stage.id}.failed`, label: "all that failed", type: "list", sample: sample?.failed });
    collectFields(parts.output, sample?.output, `stages.${stage.id}.output`, [], options, 0);
    groups.push({ key: `stage-${position}`, title: `Step ${position + 1}: ${stageName(stage, position)}`, base: `stages.${stage.id}.output`, options: options.slice(0, MAX_OPTIONS) });
  }
  const again: ValueOption[] = [];
  if (stages.slice(index).some((stage) => stage.kind === "gate:review" && stage.on_reject === "redo")) again.push({ path: "review.feedback", label: "the reason of the last no", type: "text" });
  stages.slice(index).forEach((stage, offset) => {
    const from = stages.findIndex((candidate) => candidate.id === asObject(stage.on_content_failure).rerun_from);
    if (from >= 0 && from <= index && !isGate(stage.kind)) again.push({ path: `run.vars.recovery.${stage.id}`, label: `why step ${index + offset + 1} failed`, type: "text" });
  });
  if (again.length) groups.push({ key: "again", title: "When it is made again", about: "Empty the first time.", options: again });
  return groups;
}

/** A path as a person reads it: “title” from step 1, Read the page. */
export function describePath(path: string, stages: Stage[]): string {
  const clean = plainPath(path);
  if (clean === "item") return "the whole item";
  if (clean === "item_index") return "the place in the list";
  if (isItemPath(clean)) return `“${pathWords(clean.split(".").slice(1))}” of the item`;
  if (clean === "review.feedback") return "the reason of the last no";
  if (clean === "run.vars") return "all start values";
  if (clean.startsWith("run.vars.recovery.")) return "why the step failed before";
  if (clean.startsWith("run.vars.")) return `the start value “${pathWords(clean.split(".").slice(2))}”`;
  const found = stageOfPath(clean, stages);
  if (!found) return `“${clean}”`;
  const index = stages.indexOf(found.stage);
  const from = `step ${index + 1}, ${stageName(found.stage, index)}`;
  const parts = found.rest[0] === "output" ? found.rest.slice(1) : found.rest;
  if (!parts.length) return `the whole result of ${from}`;
  if (found.rest[0] === "items" && found.rest.length === 1) return `all results of ${from}`;
  if (found.rest[0] === "failed" && found.rest.length === 1) return `all that failed in ${from}`;
  return `“${pathWords(parts)}” from ${from}`;
}
/** Free text with its inserted values written as words. */
export function describeText(value: string, stages: Stage[]): string {
  return value.replace(/\{\{\s*([a-zA-Z0-9_.-]+\??)\s*\}\}/g, (_found, path: string) => {
    const clean = plainPath(path);
    const parts = isItemPath(clean) ? clean.split(".").slice(1) : clean.startsWith("run.vars.") ? clean.split(".").slice(2) : stageOfPath(clean, stages)?.rest.filter((part) => part !== "output") ?? [clean];
    return `[${parts.length ? pathWords(parts.slice(-1)) : words(clean)}]`;
  });
}

/** Item fields that a step reads although the list does not declare them. */
export function unknownItemFields(stage: Stage, before: Stage[], operations: ProductionOperation[]): Array<{ field: string; input: string }> {
  if (stage.kind !== "for_each") return [];
  const { schema } = itemOf(stage.items, before, operations);
  if (!schema || (!Object.keys(asObject(schema.properties)).length && schema.additionalProperties !== false)) return [];
  return Object.entries(asObject(argumentsOf(stage))).flatMap(([input, value]) => {
    const path = wholePath(value);
    const field = path && plainPath(path).startsWith("item.") ? plainPath(path).slice(5) : "";
    // An open list such as {} says nothing about its fields, so only a missing name counts.
    return field && !hasPath(schema, field.split(".")) ? [{ field, input }] : [];
  });
}
function hasPath(schema: Json, parts: string[]): boolean {
  let current: Json = schema;
  for (const part of parts) {
    const properties = asObject(current.properties);
    if (/^\d+$/.test(part) && current.items) { current = asObject(current.items); continue; }
    if (!Object.keys(properties).length) return true;
    if (!(part in properties)) return false;
    current = asObject(properties[part]);
  }
  return true;
}
