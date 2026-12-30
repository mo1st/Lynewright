// One plain sentence for each step, so that a line can be read from top to bottom.
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { argumentsOf, asObject, isObject, operationName, short, stageOperation, text, wholePath, words, type Stage } from "./model";
import { describePath, describeText, pathWords } from "./values";

const COMPARISONS: Record<string, string> = { "=": "is", "!=": "is not", ">": "is more than", ">=": "is at least", "<": "is less than", "<=": "is at most", exists: "is there" };
export const comparisonWords = (op: string) => COMPARISONS[op] ?? op;
const plain = (value: unknown) => value === true ? "yes" : value === false ? "no" : value === null ? "empty" : typeof value === "string" || typeof value === "number" ? `“${value}”` : "a fixed value";

export function durationWords(seconds: number): string {
  const [amount, unit] = seconds && seconds % 86400 === 0 ? [seconds / 86400, "day"] : seconds && seconds % 3600 === 0 ? [seconds / 3600, "hour"] : seconds && seconds % 60 === 0 ? [seconds / 60, "minute"] : [seconds, "second"];
  return `${amount} ${unit}${amount === 1 ? "" : "s"}`;
}

export function explainStage(stage: Stage, index: number, stages: Stage[], operations: ProductionOperation[]): string {
  const before = stages.slice(0, index);
  const from = (value: unknown) => { const path = wholePath(value); return path === null ? "a list" : describePath(path, stages); };
  switch (stage.kind) {
    case "operation": case "stepped_operation": case "async_operation": {
      const operation = stageOperation(stage, operations);
      if (!operation && !text(stage.operation) && !text(stage.operation_id)) return "Calls a tool. Choose which one.";
      const values = Object.values(asObject(argumentsOf(stage))).map(wholePath).filter((path): path is string => path !== null);
      const using = values.length ? ` with ${describePath(values[0], stages)}${values.length > 1 ? " and more" : ""}` : "";
      return `${stage.kind === "async_operation" ? "Starts" : "Calls"} “${operationName(stage, operation)}”${using}${stage.kind === "async_operation" ? " and waits until the job is ready" : ""}.`;
    }
    case "for_each": {
      if (!text(stage.items)) return "Does something for every item of a list. Choose the list.";
      const many = typeof stage.concurrency === "number" && stage.concurrency > 1 ? `, ${stage.concurrency} at a time` : "";
      const chosen = text(stage.operation) || text(stage.operation_id);
      return `${chosen ? `Calls “${operationName(stage, stageOperation(stage, operations))}”` : "Calls a tool"} for every item of ${from(stage.items)}${many}.`;
    }
    case "map": {
      if (!text(stage.items)) return "Sorts and filters a list. Choose the list.";
      const where = asObject(stage.where);
      const sort = asObject(stage.sort);
      return [`Takes ${from(stage.items)}`,
        isObject(stage.where) && text(where.path) ? `keeps those where ${pathWords(text(where.path).split("."))} ${comparisonWords(text(where.op))}${where.op === "exists" ? "" : ` ${plain(where.value)}`}` : "",
        isObject(stage.sort) && text(sort.path) ? `sorts by ${pathWords(text(sort.path).split("."))}, ${sort.order === "desc" ? "highest" : "lowest"} first` : "",
        typeof stage.limit === "number" ? `keeps the first ${stage.limit}` : ""].filter(Boolean).join(", ") + ".";
    }
    case "gate:review": {
      const no = stage.on_reject === "redo" ? " After a no, it is made again." : "";
      if (typeof stage.items_template === "string") return stage.items_template ? `Asks a person about every item of ${from(stage.items_template)}.${no}` : "Asks a person. Choose what to show.";
      const items = Array.isArray(stage.items_template) ? stage.items_template : [];
      const first = asObject(items[0]);
      const title = text(first.label ?? first.title ?? first.name ?? first.caption ?? first.text);
      return `Asks a person about ${title ? `“${short(describeText(title, stages))}”` : "the result"}${items.length > 1 ? ` and ${items.length - 1} more` : ""}.${no}`;
    }
    case "gate:choice": {
      if (typeof stage.options_template === "string") return stage.options_template ? `Lets a person choose one of ${from(stage.options_template)}.` : "Lets a person choose. Say from what.";
      const names = (Array.isArray(stage.options_template) ? stage.options_template : []).map((item) => text(isObject(item) ? item.label ?? item.title ?? item.name : item)).filter(Boolean).map((name) => describeText(name, stages));
      return names.length ? `Lets a person choose: ${short(names.join(", "), 80)}.` : "Lets a person choose. Write the options.";
    }
    case "condition": {
      const when = asObject(stage.when);
      if (!text(when.path)) return "Goes on only if something is true. Choose the value to look at.";
      const what = describePath(text(when.path), before.length ? stages : before);
      const test = "equals" in when ? `is ${plain(when.equals)}` : when.truthy === false ? "is empty" : "is not empty";
      return when.action === "stop" ? `Goes on only if ${what} ${test}. Otherwise the line ends here, without an error.` : `Notes whether ${what} ${test}. The line goes on either way.`;
    }
    case "notify": return text(stage.message_template) ? `Sends the message “${short(describeText(text(stage.message_template), stages), 80)}”` : "Sends a message. Write its text.";
    default: return words(stage.kind);
  }
}
