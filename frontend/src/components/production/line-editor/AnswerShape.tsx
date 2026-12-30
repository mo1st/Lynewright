// What an answer must contain, as rows of a name and a kind instead of a JSON schema.
import { Plus } from "lucide-react";
import { Button } from "../../ui/Button";
import { Checkbox, Select } from "../../ui/FormControls";
import { EntryButtons, moved, NameField, usedTwice, useRows } from "./boxes";
import { asObject, isObject, text, withField, type Json } from "./model";
import { Field } from "./scope";
import styles from "./LineEditor.module.css";

type ShapeKind = "text" | "number" | "whole" | "boolean" | "choice" | "texts" | "rows" | "group";
const KINDS: Array<[ShapeKind, string]> = [["text", "Text"], ["number", "Number"], ["whole", "Whole number"], ["boolean", "Yes or no"], ["choice", "One of these"], ["texts", "List of texts"], ["rows", "List with parts"], ["group", "Group with parts"]];
const emptyGroup = (): Json => ({ type: "object", properties: {}, required: [], additionalProperties: false });
const START: Record<ShapeKind, () => Json> = {
  text: () => ({ type: "string" }), number: () => ({ type: "number" }), whole: () => ({ type: "integer" }), boolean: () => ({ type: "boolean" }), choice: () => ({ type: "string", enum: [] }),
  texts: () => ({ type: "array", items: { type: "string" } }), rows: () => ({ type: "array", items: emptyGroup() }), group: emptyGroup,
};
function kindOf(schema: unknown): ShapeKind | null {
  const own = asObject(schema);
  if (own.type === "string") return Array.isArray(own.enum) ? own.enum.every((item) => typeof item === "string") ? "choice" : null : "text";
  if (own.type === "number") return "number";
  if (own.type === "integer") return "whole";
  if (own.type === "boolean") return "boolean";
  if (own.type === "object") return fitsAnswerShape(own) ? "group" : null;
  if (own.type !== "array") return null;
  const items = kindOf(own.items);
  return items === "text" ? "texts" : items === "group" ? "rows" : null;
}
/** Whether the rows can show all of a schema. If not, the caller offers the general boxes. */
export function fitsAnswerShape(value: unknown): boolean {
  if (value === undefined || isObject(value) && !Object.keys(value).length) return true;
  const own = asObject(value);
  return own.type === "object" && (own.properties === undefined || isObject(own.properties)) && !["$ref", "anyOf", "oneOf", "allOf"].some((key) => key in own) && Object.values(asObject(own.properties)).every((item) => kindOf(item) !== null);
}

type Row = { name: string; schema: Json; needed: boolean };
const read = (value: Json): Row[] => Object.entries(asObject(value.properties)).map(([name, schema]) => ({ name, schema: asObject(schema), needed: Array.isArray(value.required) && value.required.includes(name) }));
function write(rows: Row[], value: Json): Json {
  const properties: Json = {};
  const required: string[] = [];
  for (const row of rows) if (row.name && !(row.name in properties)) { properties[row.name] = row.schema; if (row.needed) required.push(row.name); }
  return { ...(Object.keys(value).length ? value : emptyGroup()), properties, required };
}

export default function AnswerShape({ value, onChange, inside = "the answer" }: { value: Json; onChange: (value: Json) => void; inside?: string }) {
  const [rows, change] = useRows(value, read, write, onChange);
  const update = (index: number, part: Partial<Row>) => change(rows.map((row, position) => position === index ? { ...row, ...part } : row));
  return <div className={styles.entries}>
    {rows.map((row, index) => {
      const kind = kindOf(row.schema) ?? "text";
      const name = row.name || `part ${index + 1}`;
      const items = asObject(row.schema.items);
      return <div className={styles.entry} key={index}>
        <div className={styles.entryBody}>
          <div className={styles.shapeRow}>
            <NameField label="Name" ariaLabel={`Name of part ${index + 1} of ${inside}`} value={row.name} placeholder="For example title" error={usedTwice(rows, index)} onChange={(next) => update(index, { name: next })} />
            <Field label="Kind">{(control) => <Select {...control} aria-label={`Kind of ${name}`} value={kind} onChange={(event) => update(index, { schema: { ...(row.schema.description ? { description: row.schema.description } : {}), ...START[event.target.value as ShapeKind]() } })}>{KINDS.map(([item, label]) => <option key={item} value={item}>{label}</option>)}</Select>}</Field>
            <Checkbox label={<>Always there<span className="sr-only">: {name}</span></>} checked={row.needed} onChange={(event) => update(index, { needed: event.target.checked })} />
          </div>
          <NameField label="What it is" ariaLabel={`What ${name} is`} value={text(row.schema.description)} placeholder="Optional, for example a headline of at most ten words" onChange={(next) => update(index, { schema: withField(row.schema, "description", next || undefined) })} />
          {kind === "choice" ? <Choices name={name} value={row.schema.enum as string[]} onChange={(next) => update(index, { schema: { ...row.schema, enum: next } })} /> : null}
          {kind === "group" ? <fieldset className={styles.group}><legend>Parts of {name}</legend><AnswerShape value={row.schema} inside={name} onChange={(next) => update(index, { schema: next })} /></fieldset> : null}
          {kind === "rows" ? <fieldset className={styles.group}><legend>Parts of each entry in {name}</legend><AnswerShape value={items} inside={name} onChange={(next) => update(index, { schema: { ...row.schema, items: next } })} /></fieldset> : null}
        </div>
        <EntryButtons name={name} index={index} count={rows.length} onMove={(offset) => change(moved(rows, index, offset))} onRemove={() => change(rows.filter((_, position) => position !== index))} />
      </div>;
    })}
    <Button variant="secondary" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => change([...rows, { name: "", schema: { type: "string" }, needed: true }])}>Add a part<span className="sr-only"> to {inside}</span></Button>
  </div>;
}

const readChoices = (value: string[]) => [...value];
const writeChoices = (rows: string[]) => rows.filter((item, index) => item && rows.indexOf(item) === index);
function Choices({ name, value, onChange }: { name: string; value: string[]; onChange: (value: string[]) => void }) {
  const [rows, change] = useRows(value, readChoices, writeChoices, onChange);
  return <div className={styles.entries}>{rows.map((item, index) => <div className={styles.entry} key={index}><div className={styles.entryBody}><NameField label={`Choice ${index + 1}`} ariaLabel={`Choice ${index + 1} of ${name}`} value={item} onChange={(next) => change(rows.map((row, position) => position === index ? next : row))} /></div>
    <EntryButtons name={`choice ${index + 1}`} index={index} count={rows.length} onRemove={() => change(rows.filter((_, position) => position !== index))} /></div>)}
    <Button variant="ghost" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => change([...rows, ""])}>Add a choice<span className="sr-only"> to {name}</span></Button></div>;
}
