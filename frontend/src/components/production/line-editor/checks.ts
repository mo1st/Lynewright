// Finds what the server would refuse, and says it at the field where it can be put right.
// Only rules of validate_definition in line_engine.py are here: a line the server accepts is never stopped.
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { argumentsOf, asObject, callsTool, FIELD_PATH, hasTemplate, inputName, isGate, isItemPath, isObject, isOperation, plainPath, rerunTargets, STAGE_ID, stageName, stageOfPath, stageOperation, stagePaths, text, wholePath, type Draft, type Stage } from "./model";

/** `missing`: not filled in yet. `wrong`: filled in, but it cannot work. */
export type Problem = { stage: number; field: string; message: string; kind: "missing" | "wrong" };

// Lynewright fills these in itself.
export const OWN_ARGUMENTS = ["project_id", "idempotency_key"];
const LIMITS: Array<{ field: string; name: string; low: number; high: number; whole: boolean }> = [
  { field: "concurrency", name: "How many at once", low: 1, high: 10, whole: true },
  { field: "max_items", name: "The most items", low: 1, high: 500, whole: true },
  { field: "limit", name: "The limit", low: 1, high: 500, whole: true },
  { field: "options_limit", name: "The most options", low: 1, high: 8, whole: true },
  { field: "max_redo_rounds", name: "The number of rounds", low: 1, high: 5, whole: true },
  { field: "auto_retry", name: "The number of tries", low: 0, high: 6, whole: true },
  { field: "timeout_seconds", name: "The time for one call", low: 1, high: 300, whole: false },
  ...["poll_interval_seconds", "poll_interval_max_seconds", "max_wait_seconds", "remind_after_seconds", "expires_after_seconds"].map((field) => ({ field, name: "This time", low: 0, high: Infinity, whole: false })),
];

function typeFits(value: unknown, type: unknown): boolean {
  return (Array.isArray(type) ? type : [type]).some((kind) => kind === "null" ? value === null : kind === "object" ? isObject(value) : kind === "array" ? Array.isArray(value)
    : kind === "integer" ? Number.isInteger(value) : kind === "number" ? typeof value === "number" : typeof value === kind);
}

function checkStage(stage: Stage, index: number, stages: Stage[], operations: ProductionOperation[]): Problem[] {
  const found: Problem[] = [];
  const add = (field: string, message: string, kind: Problem["kind"] = "wrong") => found.push({ stage: index, field, message, kind });
  const before = stages.slice(0, index);

  if (!stage.id) add("id", "This step needs an id.", "missing");
  else if (!STAGE_ID.test(stage.id)) add("id", "Use letters, digits, - and _ only, and start with a letter or a digit.");
  else if (before.some((item) => item.id === stage.id)) add("id", "Another step already has this id. Choose a different one.");

  for (const { field, name, low, high, whole } of LIMITS) {
    const value = stage[field];
    if (value === undefined || (field === "limit" && value === null)) continue;
    if (typeof value !== "number" || value < low || value > high || (whole && !Number.isInteger(value))) add(field, high === Infinity ? `${name} must be 0 or more.` : `${name} must be ${whole ? "a whole number " : ""}from ${low} to ${high}.`);
  }

  // The same path may stand in a step twice; one message is enough.
  for (const path of new Set(stagePaths(stage))) {
    const clean = plainPath(path);
    if (clean === "review.feedback" || clean === "run.vars" || clean.startsWith("run.vars.")) continue;
    if (isItemPath(clean)) {
      if (!["for_each", "map"].includes(stage.kind)) add("values", `“${clean}” only works inside a step that repeats. Choose another value.`);
      continue;
    }
    if (!clean.startsWith("stages.")) { add("values", `“${clean}” is not a value that a step can read. Choose one with “Insert a value”.`); continue; }
    if (stageOfPath(clean, [...before, stage])) continue;
    const later = stageOfPath(clean, stages);
    add("values", later ? `This step reads the result of step ${stages.indexOf(later.stage) + 1}, ${stageName(later.stage, stages.indexOf(later.stage))}, which runs later. Move one of them, or choose another value.` : `This step reads the result of “${clean.split(".")[1]}”, but there is no such step. Choose another value.`);
  }

  if (stage.kind === "for_each" || stage.kind === "map") {
    const path = wholePath(stage.items);
    if (!text(stage.items)) add("items", "Choose the list.", "missing");
    else if (path === null || !(plainPath(path) === "run.vars" || /^(run\.vars|stages)\./.test(path))) add("items", "Choose a start value or the result of an earlier step.");
  }
  if (callsTool(stage.kind)) checkOperation(stage, operations, before, add);
  if (stage.kind === "map") checkMap(stage, add);
  if (stage.kind === "condition") {
    const path = text(asObject(stage.when).path);
    if (!path) add("when.path", "Choose the value to look at.", "missing");
    else if (!/^run\.vars(\.|$)|^stages\./.test(path)) add("when.path", "Choose a start value or the result of an earlier step.");
  }
  if (stage.kind === "gate:choice" && !(Array.isArray(stage.options_template) || typeof stage.options_template === "string")) add("options_template", "Say what can be chosen.", "missing");
  if (stage.kind === "gate:choice" && stage.options_template === "") add("options_template", "Choose the list with the options.", "missing");
  if (stage.kind === "gate:choice" && isObject(stage.regenerate) && !rerunTargets(stages, index, false).some((item) => item.id === asObject(stage.regenerate).rerun_from)) add("regenerate", "Choose the step that makes the options. No other question may stand in between.");
  if (stage.kind === "gate:review") {
    if (!(Array.isArray(stage.items_template) || typeof stage.items_template === "string")) add("items_template", "Say what to show.", "missing");
    if (stage.items_template === "") add("items_template", "Choose the list to show.", "missing");
    if (Array.isArray(stage.items_template) && stage.items_template.every((item) => isObject(item) && Object.entries(item).every(([key, value]) => key === "id" || value === ""))) add("items_template", "The person would see nothing. Write a title, or choose the result to show.", "missing");
    if (stage.redo_stage !== undefined && !before.some((item) => item.id === stage.redo_stage)) add("redo_stage", "Choose an earlier step.");
  }
  if (stage.on_content_failure !== undefined) {
    const recovery = asObject(stage.on_content_failure);
    if (isGate(stage.kind) || !rerunTargets(stages, index, true).some((item) => item.id === recovery.rerun_from)) add("on_content_failure", "Choose this step or an earlier one that calls a tool, with no question in between.");
  }
  return found;
}

function checkOperation(stage: Stage, operations: ProductionOperation[], before: Stage[], add: (field: string, message: string, kind?: Problem["kind"]) => void): void {
  if (!text(stage.operation_id) && !text(stage.operation) && !text(stage.operation_name)) { add("operation", "Choose the tool.", "missing"); return; }
  const operation = stageOperation(stage, operations);
  if (!operation) { if (operations.length) add("operation", `The tool “${text(stage.operation) || text(stage.operation_id)}” is not switched on in this project. Choose another one, or switch it on under Integrations.`); return; }
  if ((operation as { requires_review_gate?: boolean }).requires_review_gate === true && !before.some((item) => item.kind === "gate:review")) add("operation", "This tool publishes something. Put a step “Ask a person” before it.");
  const args = argumentsOf(stage);
  const properties = operation.schema?.properties;
  if (!properties || !isObject(args)) return;
  const given = { ...asObject(stage.args_defaults), ...args };
  for (const key of operation.schema.required ?? []) {
    if (!(key in given) && !OWN_ARGUMENTS.includes(key)) add(`args.${key}`, `“${inputName(key, properties[key])}” is needed.`, "missing");
  }
  for (const [key, value] of Object.entries(given)) {
    const schema = properties[key];
    if (!schema) { if (operation.schema.additionalProperties === false) add(`args.${key}`, `This tool does not know “${key}”. Remove it.`); continue; }
    if (hasTemplate(value)) continue;
    if (schema.type && !typeFits(value, schema.type)) add(`args.${key}`, `“${inputName(key, schema)}” has the wrong kind of value.`);
    else if (Array.isArray(schema.enum) && !schema.enum.includes(value)) add(`args.${key}`, `Choose one of: ${schema.enum.map(String).join(", ")}.`);
  }
  if (isOperation(stage.kind) && stage.kind === "async_operation" && !operation.async && !isObject(stage.status_operation)) add("status_operation", "Choose the tool that says whether the job is ready.", "missing");
}

function checkMap(stage: Stage, add: (field: string, message: string, kind?: Problem["kind"]) => void): void {
  const fields = asObject(stage.fields);
  for (const [name, value] of Object.entries(fields)) {
    if (!name) add("fields", "Every field needs a name.", "missing");
    const path = wholePath(value);
    if (path === null ? hasTemplate(value) : !isItemPath(path)) add("fields", `“${name}” can only be a field of the item or a fixed value.`);
  }
  const where = asObject(stage.where);
  if (isObject(stage.where)) {
    if (!FIELD_PATH.test(text(where.path))) add("where", "Choose the field to compare.", text(where.path) ? "wrong" : "missing");
    else if (where.op !== "exists" && !("value" in where)) add("where", "Say what to compare it with.", "missing");
  }
  if (isObject(stage.sort) && !FIELD_PATH.test(text(stage.sort.path))) add("sort", "Choose the field to sort by.", text(stage.sort.path) ? "wrong" : "missing");
}

export function findProblems(draft: Draft, operations: ProductionOperation[]): Problem[] {
  const found: Problem[] = [];
  if (!draft.name.trim()) found.push({ stage: -1, field: "name", message: "Give the line a name.", kind: "missing" });
  if (!draft.id.trim()) found.push({ stage: -1, field: "line-id", message: "The line needs an id.", kind: "missing" });
  if (!draft.definition.stages.length) found.push({ stage: -1, field: "stages", message: "Add at least one step.", kind: "missing" });
  return [...found, ...draft.definition.stages.flatMap((stage, index) => checkStage(stage, index, draft.definition.stages, operations))];
}

/** Words of an error of the server, mapped to our field names. */
const SERVER_WORDS: Array<[RegExp, string]> = [
  [/on_content_failure/, "on_content_failure"], [/regenerate/, "regenerate"], [/\bdrop\b/, "drop"], [/redo_stage/, "redo_stage"], [/max_redo_rounds/, "max_redo_rounds"], [/items_template/, "items_template"], [/options_template/, "options_template"],
  [/options_limit/, "options_limit"], [/timeout_seconds/, "timeout_seconds"], [/auto_retry/, "auto_retry"], [/concurrency/, "concurrency"], [/max_items/, "max_items"], [/where/, "where"], [/sort/, "sort"], [/\blimit\b/, "limit"], [/condition/, "when.path"],
  [/status/, "status_operation"], [/\bitems must\b/, "items"], [/fields?\b.*(template|item)/, "fields"], [/operation|contract/, "operation"],
];
/** The step and the field that an answer such as “Stage check argument url does not match…” is about. */
export function serverProblem(message: string, stages: Stage[]): Problem | null {
  const id = message.match(/\bstage ([A-Za-z0-9_.-]*[A-Za-z0-9_-])/i)?.[1];
  const stage = stages.findIndex((item) => item.id === id);
  if (stage < 0) return null;
  const argument = message.match(/argument (?!s\b)([\w-]+)/)?.[1] ?? message.match(/(?:unknown argument|missing required arguments) for [^:]+: ([\w-]+)/)?.[1];
  const field = argument ? `args.${argument}` : SERVER_WORDS.find(([pattern]) => pattern.test(message))?.[1] ?? "values";
  return { stage, field, message, kind: "wrong" };
}
