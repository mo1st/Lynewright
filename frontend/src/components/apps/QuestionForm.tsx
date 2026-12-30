import { useId, useRef, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import type { Answers, IdeaQuestion } from "../../api/ideas";
import { Button, Checkbox, FieldGrid, FormField, Input, Select, Textarea } from "../ui";
import { answersOf, choiceId, choiceText, emptyRow, isAsked, problemsOf, startValues, type Row, type Value, type Values } from "./answers";
import styles from "./Apps.module.css";

const LANGUAGES = ["en", "ar", "fr", "es", "de", "it", "pt", "nl", "tr", "pl", "ru", "uk", "fa", "ur", "hi", "bn", "id", "zh", "ja", "ko", "sw"];
function languageName(code: string): string {
  try { return new Intl.DisplayNames(["en"], { type: "language" }).of(code) ?? code; } catch { return code; }
}
const ownTimezone = () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
/** The time zones that the browser knows, with the one of this computer first. */
function timezones(value: string): string[] {
  let all: string[] = [];
  try { all = (Intl as { supportedValuesOf?: (key: "timeZone") => string[] }).supportedValuesOf?.("timeZone") ?? []; } catch { /* An old browser: UTC and its own zone are enough. */ }
  return [...new Set([ownTimezone(), "UTC", value, ...all].filter(Boolean))];
}
const INPUT_TYPES: Record<string, string> = { url: "url", time: "time", colour: "color" };
const place = (base: string, key: string) => `${base}-${key.replace(/[^a-zA-Z0-9_-]/g, "-")}`;

/** One box for one answer. It is a component of its own at the top level, so typing never loses the cursor. */
function Answer({ id, question, value, error, inTable = false, onChange }: { id: string; question: IdeaQuestion; value: string; error?: string; inTable?: boolean; onChange: (value: string) => void }) {
  const control = { id, value, maxLength: question.limit, "aria-invalid": error ? true as const : undefined, "aria-describedby": error ? `${id}-error` : undefined, onChange: (event: { target: { value: string } }) => onChange(event.target.value) };
  const example = question.example === undefined ? undefined : `For example ${String(question.example)}`;
  const list = question.type === "lines" || question.type === "list";
  const help = question.help ?? (list && !inTable ? "One on each line." : "");
  const { maxLength, ...select } = control; void maxLength;
  return <FormField label={question.required || inTable ? question.text : <>{question.text} <small>(optional)</small></>} htmlFor={id} helpText={help || undefined} error={error ? <span id={`${id}-error`}>{error}</span> : undefined}>
    {question.type === "yes_no" ? <Select {...select}>{value ? null : <option value="">Choose…</option>}<option value="yes">Yes</option><option value="no">No</option></Select>
      : question.type === "language" ? <Select {...select}>{[...new Set([...(question.choices ?? []).map(choiceId), value, ...LANGUAGES].filter(Boolean))].map((code) => <option key={code} value={code}>{(question.choices ?? []).filter((choice) => choiceId(choice) === code).map(choiceText)[0] ?? languageName(code)}</option>)}</Select>
        : question.type === "timezone" ? <Select {...select}>{timezones(value).map((zone) => <option key={zone} value={zone}>{zone.replaceAll("_", " ")}</option>)}</Select>
        : question.choices?.length ? <Select {...select}>{value ? null : <option value="">Choose…</option>}{question.choices.map((choice) => <option key={choiceId(choice)} value={choiceId(choice)}>{choiceText(choice)}</option>)}</Select>
          : question.type === "long_text" || (list && !inTable) ? <Textarea {...control} rows={inTable ? 2 : 3} placeholder={example} />
            : <Input {...control} type={INPUT_TYPES[question.type ?? ""] ?? "text"} inputMode={question.type === "number" ? "decimal" : undefined} placeholder={example} />}
  </FormField>;
}

function TableAnswer({ base, question, rows, errors, onChange }: { base: string; question: IdeaQuestion; rows: Row[]; errors: Record<string, string>; onChange: (rows: Row[]) => void }) {
  const columns = question.columns ?? [];
  const add = useRef<HTMLButtonElement>(null);
  const change = (key: string, column: string, value: string | boolean) => onChange(rows.map((row) => row.key === key ? { ...row, cells: { ...row.cells, [column]: value } } : row));
  const cell = (row: Row, column: IdeaQuestion) => {
    const key = `${question.id}.${row.key}.${column.id}`;
    const value = row.cells[column.id];
    return typeof value === "boolean" ? <Checkbox key={column.id} label={column.text} checked={value} onChange={(event) => change(row.key, column.id, event.target.checked)} />
      : <Answer key={column.id} id={place(base, key)} question={column} inTable value={value ?? ""} error={errors[key]} onChange={(next) => change(row.key, column.id, next)} />;
  };
  return <fieldset className={styles.group} id={place(base, question.id)} tabIndex={-1} aria-describedby={errors[question.id] ? `${place(base, question.id)}-error` : undefined}>
    <legend>{question.text}</legend>
    {question.help ? <p className="ui-muted">{question.help}</p> : null}
    {rows.map((row, index) => <div key={row.key} role="group" aria-label={`Number ${index + 1}`} className={styles.tableRow}>
      <FieldGrid>{columns.filter((column) => !column.more).map((column) => cell(row, column))}</FieldGrid>
      {columns.some((column) => column.more) ? <details><summary>More</summary><FieldGrid>{columns.filter((column) => column.more).map((column) => cell(row, column))}</FieldGrid></details> : null}
      <div><Button size="sm" variant="ghost" icon={<Trash2 size={14} aria-hidden="true" />} onClick={() => { onChange(rows.filter((item) => item.key !== row.key)); add.current?.focus(); }}>Remove<span className="sr-only"> number {index + 1}</span></Button></div>
    </div>)}
    {errors[question.id] ? <p className={styles.bad} id={`${place(base, question.id)}-error`} role="alert">{errors[question.id]}</p> : null}
    <div><Button ref={add} size="sm" variant="secondary" icon={<Plus size={14} aria-hidden="true" />} disabled={question.most !== undefined && rows.length >= question.most} onClick={() => onChange([...rows, emptyRow(columns)])}>{rows.length ? "Add another" : "Add one"}</Button></div>
  </fieldset>;
}

/**
 * Questions as a form. Nothing in it is a technical word; each box says with an example what fits.
 * `fresh`: nobody has answered yet, so times are taken as those of this person and not as UTC.
 */
export default function QuestionForm({ questions, submitLabel, busy, fresh = false, onSubmit }: { questions: IdeaQuestion[]; submitLabel: string; busy: boolean; fresh?: boolean; onSubmit: (answers: Answers) => void }) {
  const base = useId();
  const [values, setValues] = useState<Values>(() => ({ ...startValues(questions), ...(fresh ? Object.fromEntries(questions.filter((question) => question.type === "timezone").map((question) => [question.id, ownTimezone()])) : {}) }));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const more = useRef<HTMLDetailsElement>(null);
  const set = (id: string, value: Value) => setValues((current) => ({ ...current, [id]: value }));
  const submit = () => {
    // Another ready-made one has other questions, so these need no answer any more.
    const other = questions.find((question) => question.id === "starter" && question.default);
    if (other && values.starter !== other.default) { onSubmit({ starter: values.starter }); return; }
    const wrong = problemsOf(questions, values);
    setErrors(wrong);
    const first = Object.keys(wrong)[0];
    if (!first) { onSubmit(answersOf(questions, values)); return; }
    if (questions.find((question) => question.id === first.split(".")[0])?.more && more.current) more.current.open = true;
    document.getElementById(place(base, first))?.focus();
  };
  const asked = questions.filter((question) => isAsked(question, values));
  const field = (question: IdeaQuestion) => {
    const value = values[question.id];
    if (question.type === "table") return <TableAnswer key={question.id} base={base} question={question} rows={value as Row[]} errors={errors} onChange={(rows) => set(question.id, rows)} />;
    if (question.type === "choices") {
      const chosen = value as string[];
      return <fieldset key={question.id} id={place(base, question.id)} tabIndex={-1} className={styles.group}><legend>{question.text}</legend><div className={styles.choices}>{(question.choices ?? []).map((choice) => <Checkbox key={choiceId(choice)} label={choiceText(choice)} checked={chosen.includes(choiceId(choice))} onChange={(event) => set(question.id, event.target.checked ? [...chosen, choiceId(choice)] : chosen.filter((item) => item !== choiceId(choice)))} />)}</div>
        {errors[question.id] ? <p className={styles.bad} role="alert">{errors[question.id]}</p> : null}</fieldset>;
    }
    return <Answer key={question.id} id={place(base, question.id)} question={question} value={String(value ?? "")} error={errors[question.id]} onChange={(next) => set(question.id, next)} />;
  };
  const extra = asked.filter((question) => question.more);
  return <form className={styles.form} noValidate onSubmit={(event) => { event.preventDefault(); submit(); }}>
    {asked.filter((question) => !question.more).map(field)}
    {extra.length ? <details className="ui-disclosure" ref={more}><summary>More choices</summary>{extra.map(field)}</details> : null}
    <div><Button type="submit" busy={busy}>{submitLabel}</Button></div>
  </form>;
}
