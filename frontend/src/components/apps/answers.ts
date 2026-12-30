import type { Answers, IdeaQuestion, QuestionChoice } from "../../api/ideas";

/** What a person sees and types. Only what differs from the start is sent, so the server keeps its own defaults (they fit the language). */
export type Row = { key: string; cells: Record<string, string | boolean> };
export type Value = string | string[] | Row[];
export type Values = Record<string, Value>;

export const choiceId = (choice: QuestionChoice) => typeof choice === "string" ? choice : choice.id;
export const choiceText = (choice: QuestionChoice) => typeof choice === "string" ? choice : choice.text;

let counter = 0;
const newKey = () => `row-${(counter += 1)}`;

/** A default as words. `{{name}}` is filled in by the server. */
function shown(value: unknown): string {
  if (value === undefined || value === null) return "";
  const text = Array.isArray(value) ? value.map(shown).join(", ") : String(value);
  return text.includes("{{") ? "" : text;
}
export function emptyRow(columns: IdeaQuestion[], from: Record<string, unknown> = {}): Row {
  return { key: newKey(), cells: Object.fromEntries(columns.map((column) => {
    const value = from[column.id] ?? column.default;
    return [column.id, column.type === "yes_no" ? value === true : shown(value)];
  })) };
}
export function startValue(question: IdeaQuestion): Value {
  const from = question.default;
  if (question.type === "table") return Array.isArray(from) ? from.map((row) => emptyRow(question.columns ?? [], row as Record<string, unknown>)) : question.required || (question.least ?? 0) > 0 ? [emptyRow(question.columns ?? [])] : [];
  if (question.type === "choices") return Array.isArray(from) ? from.map(String) : [];
  if (question.type === "lines" || question.type === "list") return Array.isArray(from) ? from.map(shown).join("\n") : shown(from);
  if (question.type === "yes_no") return from === true ? "yes" : from === false ? "no" : "";
  return shown(from);
}
export const startValues = (questions: IdeaQuestion[]): Values => Object.fromEntries(questions.map((question) => [question.id, startValue(question)]));
const plain = (value: Value | undefined) => JSON.stringify(Array.isArray(value) ? value.map((item) => typeof item === "string" ? item : item.cells) : value ?? "");

export function isAsked(question: IdeaQuestion, values: Values): boolean {
  if (!question.when) return true;
  const other = values[question.when.question];
  return other === question.when.is || (typeof question.when.is === "boolean" && other === (question.when.is ? "yes" : "no"));
}
/** Also takes 1,5 and Arabic digits, as the server does. */
const number = (text: string) => Number(text.trim().replace(/[٠-٩]/g, (digit) => String(digit.charCodeAt(0) - 0x0660)).replace(/[,٫]/, "."));
const words = (text: string, by: string | RegExp) => text.split(by).map((item) => item.trim()).filter(Boolean);

function answer(question: IdeaQuestion, value: Value, inTable = false): unknown {
  if (question.type === "table") return (value as Row[]).filter((row) => hasWords(row)).map((row) => Object.fromEntries((question.columns ?? []).flatMap((column) => {
    const cell = row.cells[column.id];
    return typeof cell === "boolean" ? [[column.id, cell]] : String(cell ?? "").trim() ? [[column.id, answer(column, cell, true)]] : [];
  })));
  if (question.type === "choices") return value;
  const text = String(value).trim();
  if (question.type === "number") return text ? number(text) : "";
  if (question.type === "yes_no") return text === "yes";
  if (question.type === "lines" || question.type === "list") return words(text, inTable ? "," : "\n");
  return text;
}
/** A row where only choices and ticks are set was added and then left alone. */
const hasWords = (row: Row) => Object.values(row.cells).some((cell) => typeof cell === "string" && cell.trim());

export function answersOf(questions: IdeaQuestion[], values: Values): Answers {
  return Object.fromEntries(questions.filter((question) => isAsked(question, values) && plain(values[question.id]) !== plain(startValue(question))).map((question) => [question.id, answer(question, values[question.id] ?? "")]));
}

function wrong(question: IdeaQuestion, value: string): string {
  const text = value.trim();
  if (!text) return question.required ? "Please fill this in." : "";
  if (question.type === "number") {
    const amount = number(text);
    if (!Number.isFinite(amount)) return "Write a number, for example 5.";
    if (question.whole && !Number.isInteger(amount)) return "Write a whole number, for example 5.";
    if (question.min !== undefined && amount < question.min) return `The smallest number is ${question.min}.`;
    if (question.max !== undefined && amount > question.max) return `The largest number is ${question.max}.`;
  }
  if ((question.type === "url" || question.of === "url") && question.type !== "table" && text.split(/[\n,]/).some((part) => part.trim() && !/^https?:\/\/\S+$/i.test(part.trim()))) return "Write whole web addresses, beginning with https://.";
  return "";
}
/** Problems by place: `id` for a question, `id.row.column` for a box in a table. */
export function problemsOf(questions: IdeaQuestion[], values: Values): Record<string, string> {
  const found: Record<string, string> = {};
  for (const question of questions.filter((item) => isAsked(item, values))) {
    const value = values[question.id] ?? "";
    if (question.type === "table") {
      const rows = (value as Row[]).filter(hasWords);
      if (rows.length < Math.max(question.least ?? 0, question.required ? 1 : 0)) found[question.id] = (question.least ?? 1) > 1 ? `Add at least ${question.least}.` : "Add at least one.";
      for (const row of rows) for (const column of question.columns ?? []) {
        const problem = typeof row.cells[column.id] === "boolean" ? "" : wrong(column, String(row.cells[column.id] ?? ""));
        if (problem) found[`${question.id}.${row.key}.${column.id}`] = problem;
      }
    } else if (question.type === "choices") { if (question.required && !value.length) found[question.id] = "Choose at least one."; }
    else { const problem = wrong(question, String(value)); if (problem) found[question.id] = problem; }
  }
  return found;
}
